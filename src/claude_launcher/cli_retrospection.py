"""``claunch retrospection`` -- the mechanical half of retrospectives.

``claunch retro`` sends or prints the retrospective prompt pack (the agent's
half). These three commands are the engine's half (claunch-1uvx5.7/.8):

* ``signals`` -- does this run show a mechanical signal (rework, rejection,
  human, landing, slow_round, failure)? Exit 0 yes, 1 no, 2 cannot tell. A
  command for people; the workflow does not gate on it -- whether to write a
  retrospective is the session's own pick at improv-worker-v2's
  ``retro-choice`` (claunch-1uvx5.7, the user's decision).
* ``quiet`` -- file the one-line Retrospection record of a run whose session
  chose ``skip`` (``form: quiet``): the pick's reason read from the journal,
  the run's facts and mechanical signals attached. improv-worker-v2's
  ``retro-quiet`` runs it as a probe after the pick.
* ``collect`` -- aggregate the runs' journals and the Retrospection records
  of a period into one compact table, for the retrospection workflow
  (improv-retrospection-v2) to analyse.

Every command reads; ``quiet`` also files one wrap-up draft through the
daemon (the same ``POST /api/wrapup`` the ``wrapup_draft`` tool uses).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import retro_facts


def _slot(args) -> Optional[Path]:
    if getattr(args, "journal", None):
        p = Path(args.journal)
        return p.parent if p.name == "journal.jsonl" else p
    from .cflow2 import store as store_mod
    scope = args.scope or os.environ.get("CFLOW2_SCOPE") or None
    try:
        st = store_mod.RunStore(args.cwd or os.getcwd(), scope)
    except store_mod.StoreError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None
    return st.dir


def _facts(args) -> Optional[Dict[str, Any]]:
    slot = _slot(args)
    if slot is None:
        return None
    facts = retro_facts.slot_facts(slot)
    if facts is None:
        print(f"error: no run journal at {slot}/journal.jsonl", file=sys.stderr)
    return facts


def _cmd_signals(args) -> int:
    facts = _facts(args)
    if facts is None:
        return 2
    sigs = retro_facts.signals(facts, max_round_minutes=args.max_round_minutes)
    if args.json:
        print(json.dumps({"signals": sigs, "facts": retro_facts.compact(facts)}, ensure_ascii=False))
    else:
        print(retro_facts.brief(facts, sigs))
    return 0 if sigs else 1


def _issue(args) -> str:
    if args.issue:
        return args.issue
    try:
        claim = json.loads(os.environ.get("CFLOW_DATA_CLAIM") or "{}")
    except ValueError:
        claim = {}
    issue = claim.get("issue") if isinstance(claim, dict) else None
    return str(issue or os.environ.get("CFLOW_IN_ISSUE") or "")


def _auto(args) -> bool:
    text = args.auto if args.auto is not None else os.environ.get("CFLOW_IN_RETROSPECTION_AUTO_RECORD", "")
    return str(text).strip().lower() not in ("false", "0", "no", "off")


def quiet_payload(facts: Dict[str, Any], sigs: List[Dict[str, Any]], issue: str) -> Dict[str, Any]:
    """The one-line record of a run whose session chose ``skip`` at
    retro-choice: the reason comes from the journal's ``selected`` line, the
    mechanical signals ride along as facts for the cross-session comparison."""
    session = facts.get("driver") or os.environ.get("CLAUNCH_SESSION") or ""
    return {"title": f"{session} {facts.get('run')}: skipped",
            "body": retro_facts.quiet_line(facts, sigs), "trigger": "run", "run": facts.get("run") or "",
            "workflow": facts.get("workflow") or "", "issue": issue, "problems": 0, "proposals": 0,
            "form": "quiet", "facts": retro_facts.compact(facts), "signals": [s["id"] for s in sigs]}


def _cmd_quiet(args) -> int:
    facts = _facts(args)
    if facts is None:
        return 2
    sigs = retro_facts.signals(facts, max_round_minutes=args.max_round_minutes)
    payload = quiet_payload(facts, sigs, _issue(args))
    auto = _auto(args)
    body = {"kind": "retrospection", "payload": payload, "auto": auto,
            "reason": f"quiet retrospection of run {facts.get('run')}"}
    if args.dry_run:
        print(json.dumps(body, ensure_ascii=False))
        return 0
    session = os.environ.get("CLAUNCH_SESSION") or ""
    if not session:
        print("error: no $CLAUNCH_SESSION -- the record belongs to a managed session", file=sys.stderr)
        return 2
    from . import daemon_client
    client, why = daemon_client.connect_with_diagnosis()
    if client is None:
        print(f"error: cannot reach the claunch daemon: {daemon_client.unreachable_reason(why)}",
              file=sys.stderr)
        return 1
    try:
        doc = client.post("/api/wrapup", {**body, "session": session})
    except daemon_client.DaemonClientError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    d = doc.get("draft") or {}
    print(f"{payload['body']}\nrecorded: draft {d.get('id')} {d.get('status')}"
          + (f" -> {d['applied'].get('id')}" if isinstance(d.get("applied"), dict) else ""))
    return 0 if d.get("status") in ("confirmed", "draft") else 1


def _roots(args) -> List[Path]:
    if args.root:
        return [Path(r) for r in args.root]
    cwd = args.cwd or os.getcwd()
    roots = [Path(cwd)]
    try:
        out = subprocess.run(["git", "-C", cwd, "worktree", "list", "--porcelain"], capture_output=True,
                             text=True, timeout=30).stdout
        roots += [Path(line[len("worktree "):]) for line in out.splitlines() if line.startswith("worktree ")]
    except (OSError, subprocess.SubprocessError):
        pass
    seen, uniq = set(), []
    for r in roots:
        key = str(r.resolve()) if r.exists() else str(r)
        if key not in seen:
            seen.add(key)
            uniq.append(r)
    return uniq


def _iso(t: Optional[float]) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds") if t is not None else ""


def collect_doc(args) -> Dict[str, Any]:
    since = retro_facts.parse_since(args.since)
    until = retro_facts.parse_since(args.until) if args.until else None
    runs: Dict[str, Dict[str, Any]] = {}
    for root in _roots(args):
        for slot in retro_facts.run_slots(root):
            head = retro_facts.first_event(slot / "journal.jsonl")
            if args.workflow and head.get("workflow") != args.workflow:
                continue
            if not retro_facts.in_window(head.get("ts"), since, until):
                continue
            if head.get("run") in runs:
                continue
            facts = retro_facts.slot_facts(slot)
            if facts and facts.get("run"):
                runs[facts["run"]] = facts
    from . import retrospection
    try:
        recs = retrospection.records(since=_iso(since), until=_iso(until), workflow=args.workflow or "",
                                     workspace=args.workspace or "")
    except retrospection.RetrospectionError as exc:
        print(f"warning: records not read: {exc}", file=sys.stderr)
        recs = []
    doc = retro_facts.collect(list(runs.values()), recs, max_round_minutes=args.max_round_minutes,
                              top=args.top)
    doc.update({"workflow": args.workflow or "", "since": _iso(since), "until": _iso(until),
                "roots": len(_roots(args))})
    return doc


def auto_out() -> Path:
    """``--out auto``: the session's scratch directory (``$CLAUNCH_SCRATCH`` of
    the driving session, which a daemon-run probe does not inherit), named by
    the run."""
    session = os.environ.get("CLAUNCH_SESSION") or ""
    if session:
        from .daemon import paths
        base = paths.session_scratch_dir(session)
    else:
        base = Path(os.environ.get("CLAUNCH_SCRATCH") or ".")
    stamp = os.environ.get("CFLOW2_RUN") or datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return base / f"retrospection-{stamp}.md"


def summary_line(doc: Dict[str, Any], where: str) -> str:
    rec = doc["records"]
    top = ", ".join(f"{g['node']}({g['sessions']} sessions)" for g in doc["recurring"][:5])
    return (f"wrote {where} (+ .json): runs {doc['runs']}, with a signal {doc['runs_with_signal']}, "
            f"rounds {doc['rounds']['count']}; records {rec['total']} (structured {rec['structured']}, "
            f"legacy {rec['legacy']}, quiet {rec['quiet']}); recurring: {top or 'none'}")


def _cmd_collect(args) -> int:
    try:
        doc = collect_doc(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.out:
        out = auto_out() if args.out == "auto" else Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(retro_facts.render(doc), encoding="utf-8")
        out.with_suffix(".json").write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        print(summary_line(doc, str(out)))
        return 0
    print(json.dumps(doc, ensure_ascii=False, indent=1) if args.json else retro_facts.render(doc))
    return 0


def register(sub) -> None:
    p = sub.add_parser(
        "retrospection",
        help="mechanical facts for retrospectives: a run's signals, the quiet record, "
             "the cross-run collection (claunch retro sends the agent's pack)",
    )
    ps = p.add_subparsers(dest="retrospection_cmd", required=True)

    def run_args(q):
        q.add_argument("--scope", help="the run's slot (default: $CFLOW2_SCOPE, else this session's main run)")
        q.add_argument("--journal", help="a journal.jsonl (or its slot directory) to read instead")
        q.add_argument("--cwd", help="the run's directory (default: the current one)")
        q.add_argument("--max-round-minutes", type=int, default=retro_facts.MAX_ROUND_MINUTES,
                       help=f"a round above this is slow (default {retro_facts.MAX_ROUND_MINUTES})")

    s = ps.add_parser("signals", help="exit 0 when the run shows a signal, 1 when none, 2 cannot tell")
    run_args(s)
    s.add_argument("--json", action="store_true", help="the signals and the run's facts as JSON")
    s.set_defaults(func=_cmd_signals)

    q = ps.add_parser("quiet", help="file the one-line Retrospection record of a run whose session chose "
                                    "skip at retro-choice (the reason is read from the journal)")
    run_args(q)
    q.add_argument("--issue", help="the main issue (default: $CFLOW_DATA_CLAIM's issue)")
    q.add_argument("--auto", help="record at once: true|false (default: $CFLOW_IN_RETROSPECTION_AUTO_RECORD, "
                                  "else true)")
    q.add_argument("--dry-run", action="store_true", help="print the draft instead of filing it")
    q.set_defaults(func=_cmd_quiet)

    c = ps.add_parser("collect", help="aggregate a period's run journals and Retrospection records")
    c.add_argument("--since", default="7d", help="7d, 36h or an ISO date (default 7d)")
    c.add_argument("--until", default="", help="end of the window (default: now)")
    c.add_argument("--workflow", default="improv-worker-v2", help="runs of this workflow ('' = all)")
    c.add_argument("--workspace", default="", help="records of this workspace only")
    c.add_argument("--root", action="append",
                   help="a directory whose .cflow2 to read (repeatable; default: this checkout and "
                        "every git worktree of it)")
    c.add_argument("--cwd", help="the checkout to start from (default: the current directory)")
    c.add_argument("--max-round-minutes", type=int, default=retro_facts.MAX_ROUND_MINUTES)
    c.add_argument("--top", type=int, default=25, help="rows of the recurring-findings table")
    c.add_argument("--json", action="store_true")
    c.add_argument("--out", help="write the table to this .md file and the JSON beside it, and print one "
                                 "summary line; 'auto' = the session's scratch, retrospection-<run>.md")
    c.set_defaults(func=_cmd_collect)
