"""``claunch milestone ...`` -- the milestone scheduler's board and merge steps.

The verbs of :mod:`claude_launcher.milestone`, for the
``milestone-scheduler-v2`` workflow (``docs/milestone.md``). Each prints one
JSON object with ``--json``, else a short line. Exit 0 on success, 1 when the
step refuses (no epic, not a scope, not ready, a failed candidate), 2 on a
usage or board error.

No verb here answers a planner decision: the answer is a person's, on the
planner's own screen. ``hold`` and ``adopt`` record what the scheduler asked
the user and what the user approved; they answer nothing either. The one
exception is ``gds6 decision answer``, which relays an answer a person gave
(claunch-by2wu.1), and it lives in :mod:`milestone_gds6`.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Optional

from . import milestone


def _board(args) -> "milestone.CliBoard":
    return milestone.CliBoard(args.board or os.getcwd())


def _emit(args, value: dict, line: str) -> None:
    if args.json:
        print(json.dumps(value, ensure_ascii=False, indent=2))
    else:
        print(line)


def _run(func):
    def wrapped(args) -> int:
        try:
            return func(args)
        except milestone.MilestoneError as exc:
            if getattr(args, "json", False):
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            print(f"error: {exc}", file=sys.stderr)
            return 1
    return wrapped


@_run
def _cmd_epic(args) -> int:
    board = _board(args)
    epic = milestone.find_epic(board, args.spec)
    planner = milestone.planner_of(board, epic["id"])
    _emit(args, {"ok": True, "epic": epic["id"], "title": epic.get("title"),
                 "planner": planner}, f"{epic['id']} {epic.get('title') or ''}")
    return 0


@_run
def _cmd_state(args) -> int:
    st = milestone.state(_board(args), args.spec, concurrency=args.concurrency)
    _emit(args, {"ok": True, **st},
          f"{st['next']}: ready {st['ready']} active {st['active']} "
          f"decision {st['decision']} held {st['held']} deferred {st['deferred']} "
          f"clerk {st.get('clerk_wait') or []} "
          f"blocked {st['blocked']} closed {len(st['closed'])}/{st['scopes']}"
          + (f" unknown {st['unknown']}" if st.get("unknown") else "")
          + "".join(f"\n  {s}: {b.get('text')}" for s, b in (st.get("blocked_kinds") or {}).items())
          # claunch-blpc2: a decision scope is not in the hold list; say which
          # label keeps it and the command that clears it.
          + "".join(f"\n  {s}: {milestone.LABEL_DECISION} -- clear with: "
                    f"{milestone.decision_clear_command(args.spec, s)}" for s in st.get("decision") or [])
          + "".join(f"\n  warning: {w}" for w in st.get("warnings") or [])
          + (f"\n  prereq {st['prereq']['state']}: {st['prereq']['error']}"
             if (st.get("prereq") or {}).get("state") not in ("ok", "unset", None) else ""))
    return 0


def _children_of(session: str) -> dict:
    """``GET /api/sessions/<session>/children`` from the daemon, or
    :class:`milestone.MilestoneError`."""
    from . import daemon_client
    if not session:
        raise milestone.MilestoneError("--session: the scheduler session (CLAUNCH_SESSION is unset)")
    try:
        client = daemon_client.connect()
        if client is None:
            raise milestone.MilestoneError("the daemon is not running")
        return client.get(f"/api/sessions/{session}/children") or {}
    except milestone.MilestoneError:
        raise
    except Exception as exc:  # noqa: BLE001 -- one message for any client failure
        raise milestone.MilestoneError(f"children of {session} unreadable: {exc}") from exc


@_run
def _cmd_workers(args) -> int:
    st = milestone.state(_board(args), args.spec, concurrency=args.concurrency)
    kids = _children_of(args.session)
    rows = [{"name": c.get("name"), "status": c.get("status"),
             "workflow": (c.get("cflow") or {}).get("workflow") or ""}
            for c in kids.get("children") or []]
    out = milestone.workers(st, rows, kids.get("delegations") or [])
    out.update(next=st["next"], ready=st["ready"], concurrency=st["concurrency"],
               delegations=kids.get("delegations") or [])
    _emit(args, {"ok": True, **out},
          f"idle {out['idle']} active {out['active']} parked {out['parked']} "
          f"room {'-' if out['room'] is None else out['room']} · next {st['next']} "
          f"ready {st['ready']}")
    return 0


@_run
def _cmd_ready(args) -> int:
    rows = milestone.ready(_board(args), args.spec)
    _emit(args, {"ok": True, "ready": [r["id"] for r in rows]},
          "\n".join(f"{r['id']} {r.get('title') or ''}" for r in rows) or "(none)")
    return 0


@_run
def _cmd_assign(args) -> int:
    out = milestone.assign(_board(args), args.spec, args.scope, args.to,
                           concurrency=args.concurrency, by=args.by, host=args.host)
    _emit(args, {"ok": True, **out}, f"{args.scope} -> {args.to}"
          + (f" @ {args.host}" if args.host else ""))
    return 0


@_run
def _cmd_integrate(args) -> int:
    board = _board(args)
    epic = milestone.find_epic(board, args.spec)
    planner = milestone.planner_of(board, epic["id"])
    # The epic's candidate_test, when it records one, wins (claunch-nb3vu); an
    # empty value leaves integrate to run the candidate's .claunch/pool.yaml
    # ``test`` block for this machine's platform.
    test = str(planner.get("candidate_test") or "")
    out = milestone.integrate(
        board, args.spec, args.scope, worktree=args.worktree,
        branch=args.branch or str(planner.get("integration_branch") or ""),
        worker_sha=args.worker_sha, base_sha=args.base_sha, test_cmd=test,
        scratch=os.environ.get("CLAUNCH_SCRATCH") or None, partial=args.partial,
        limit=args.limit, timeout=args.timeout, unverified=args.unverified,
        worker_ref=args.worker_ref, verify=args.verify or (), fixes=args.fixes or (),
        remote=args.remote or milestone._remote(planner))
    _emit(args, {"ok": out["result"] == "merged", **out},
          f"{args.scope}: {out['result']}"
          + (f" {out.get('merge')}" if out.get("merge") else "")
          + (f" ({out.get('why')})" if out.get("why") else ""))
    return 0 if out["result"] == "merged" else 1


@_run
def _cmd_deferred_clear(args) -> int:
    board = _board(args)
    out = milestone.deferred_clear(board, args.spec, args.job, by=args.by, why=args.why)
    _emit(args, {"ok": True, **out},
          f"{args.job}: cleared ({milestone.DEFERRED_CLEARED} on {out['issue']})")
    return 0


@_run
def _cmd_publish(args) -> int:
    board = _board(args)
    planner = milestone.planner_of(board, milestone.find_epic(board, args.spec)["id"])
    out = milestone.publish(planner, args.workdir, args.branch, sha=args.sha,
                            remote=args.remote, integration=args.integration,
                            board=board)
    if out.get("warning"):
        print(f"warning: {out['warning']}", file=sys.stderr)
    _emit(args, {"ok": True, **out}, out["line"])
    return 0


@_run
def _cmd_awaiting_integrate(args) -> int:
    board = _board(args)
    failed_now = []

    def report(scope: str, status: str, why: str = "") -> None:
        if status == "failed":
            failed_now.append(scope)
        if not args.json:
            # one line per scope as it is handled, so a run cut off midway
            # still shows what was labeled (sched runs this on live runs)
            print(f"awaiting-integrate: {scope} {status}"
                  + (f" — {why}" if why else ""), flush=True)

    out = milestone.mark_candidates_awaiting(board, args.spec, on_result=report)
    if args.json:
        _emit(args, {"ok": not out["failed"], **out}, "")
    else:
        print(f"awaiting-integrate: labeled {', '.join(out['labeled']) or '-'}; "
              f"already {', '.join(out['already']) or '-'}; "
              f"failed {', '.join(failed_now) or '-'}", flush=True)
    return 1 if out["failed"] else 0


def _scope_planner(args) -> dict:
    board = _board(args)
    return milestone.planner_of(board, milestone.find_epic(board, args.spec)["id"])


@_run
def _cmd_scope_checkout(args) -> int:
    planner = _scope_planner(args)
    repo = args.repo or str(planner.get("repo") or "")
    if not repo:
        raise milestone.MilestoneError("scope-checkout: no --repo and the planner "
                                       "names no repo")
    try:
        out = milestone.scope_checkout(
            repo, args.scope, args.sha,
            scratch=args.scratch or os.environ.get("CLAUNCH_SCRATCH") or "",
            session=os.environ.get("CLAUNCH_SESSION") or "", worker=args.worker,
            integration_branch=str(planner.get("integration_branch") or ""),
            remote=args.remote or str(planner.get("remote") or "origin"))
    except milestone.ScopeCheckoutRefused as exc:
        # 6: uncommitted changes; 7: the previous scope's HEAD is nowhere
        # else -- the fixed checkout is left as it is (claunch-xneb1.1).
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc), "refused": exc.to_json()},
                             ensure_ascii=False))
        print(f"error: {exc}", file=sys.stderr)
        for line in exc.files:
            print(f"  {line}", file=sys.stderr)
        return exc.exit_code
    _emit(args, {"ok": True, **out},
          f"{out['worktree']}: {out['branch']} @ {out['head'][:12]} "
          + ("created" if out["created"] else "reused")
          + (f" (moved from {out['moved_from']})" if out.get("moved_from") else "")
          + (f", {out['cleaned']} untracked file(s) removed" if out.get("cleaned") else "")
          + "".join(f"\n  note: {n}" for n in out.get("notes", [])))
    return 0


@_run
def _cmd_scope_prune(args) -> int:
    board = _board(args)
    planner = milestone.planner_of(board, milestone.find_epic(board, args.spec)["id"])
    repo = args.repo or str(planner.get("repo") or "")
    if not repo:
        raise milestone.MilestoneError("scope-prune: no --repo and the planner "
                                       "names no repo")
    out = milestone.scope_prune(
        repo, board, integration_branch=str(planner.get("integration_branch") or ""),
        remote=args.remote or str(planner.get("remote") or "origin"),
        session=os.environ.get("CLAUNCH_SESSION") or "", dry_run=args.dry_run,
        scratch=os.environ.get("CLAUNCH_SCRATCH") or "",
        worker=args.worker if args.worker is not None
        else os.environ.get("CLAUNCH_SESSION") or "")
    lines = [("would remove " if args.dry_run else "removed ") + p for p in out["removed"]]
    lines += [("would adopt " if args.dry_run else "adopted ")
              + f"{a['moved_from']} as {a['worktree']}" for a in out.get("adopted", [])]
    lines += [f"fixed {f['worktree']}: {f['state']}" for f in out.get("fixed", [])]
    lines += [f"kept {k['worktree']}: {k['reason']}" for k in out["kept"]]
    lines += [f"unlinked {p} (a link to the removed checkout; not followed)"
              for p in out.get("unlinked", [])]
    lines += [f"partial {p['worktree']}: {len(p['left'])} path(s) left, first "
              f"{(p['left'] or ['?'])[0]} ({p['reason']})"
              for p in out["partial"]]
    _emit(args, {"ok": True, **out}, "\n".join(lines) or "no scope checkouts")
    # 0: nothing left behind; 4: a checkout was kept; 5: git unregistered a
    # checkout and left files (partial) -- so a caller cannot read past them.
    # Not 1 or 2: those are this command group's refusal and argparse's error.
    return 5 if out["partial"] else 4 if out["kept"] else 0


@_run
def _cmd_fail(args) -> int:
    if args.retract:
        if args.kind:
            raise milestone.MilestoneError("fail --retract takes no --kind")
        out = milestone.retract_failure(_board(args), args.spec, args.scope,
                                        why=args.why, by=args.by, limit=args.limit)
        _emit(args, {"ok": True, **out},
              f"{args.scope}: retracted, {out['counted']}/{out['limit']} counted"
              + (f" ({out['note']})" if out.get("note") else ""))
        return 0
    if not args.kind:
        raise milestone.MilestoneError("fail: --kind is required (or --retract)")
    out = milestone.record_failure(_board(args), args.spec, args.scope, args.kind,
                                   args.detail, limit=args.limit)
    _emit(args, {"ok": True, **out},
          f"{args.scope}: {out['counted']}/{out['limit']} counted, "
          f"{out['unreachable']} unreachable"
          + (" (same candidate again: not counted)" if out.get("repeat") else "")
          + (" -> deferred" if out["deferred"] else ""))
    return 0


#: Printed when a release reached no scheduler session (claunch-2ybw3.3): a
#: parked scheduler wait has no timer, so this line is the only sign a person
#: gets that it still waits.
WAKE_NONE = ("warning: 스케줄러가 보류 상태로 남음 — 데몬 재기동이나 스케줄러 입력 때 풀린다 "
             "({why})")


def _wake_scheduler(spec: str, text: str) -> dict:
    """Tell the scheduler of ``spec`` that a scope came free (``POST
    /api/milestone/wake``). ``{nudged, why}``; a daemon that is not up or
    refuses is ``nudged: []`` with the reason -- the board write stands."""
    from . import daemon_client
    try:
        client = daemon_client.connect()
        if client is None:
            return {"nudged": [], "why": "the daemon is not running"}
        got = client.post("/api/milestone/wake", {"spec": spec, "text": text}) or {}
    except Exception as exc:  # noqa: BLE001 -- the release is recorded either way
        return {"nudged": [], "why": f"the daemon did not take the wake: {exc}"}
    return {"nudged": list(got.get("nudged") or []), "why": str(got.get("why") or ""),
            "self": bool(got.get("self"))}


def _released(args, out: dict, what: str) -> str:
    """Wake the scheduler after ``what`` freed ``args.scope``; the extra line
    for the human output ('' when somebody was nudged)."""
    text = (f"[claunch milestone] {args.scope}: {what} — 범위가 다시 움직일 수 있다. "
            f"state 를 다시 읽는다(`claunch milestone state --spec {args.spec}`).")
    wake = _wake_scheduler(args.spec, text)
    out["wake"] = wake
    if wake["nudged"]:
        return f"\nscheduler nudged: {', '.join(wake['nudged'])}"
    if wake.get("self"):
        return ""
    warn = WAKE_NONE.format(why=wake["why"] or "no session took the nudge")
    if args.json:
        print(warn, file=sys.stderr)
        return ""
    return "\n" + warn


@_run
def _cmd_decision(args) -> int:
    out = milestone.mark_decision(_board(args), args.spec, args.scope, args.url,
                                  clear=args.clear, reason=args.reason)
    tail = _released(args, out, "결정 대기 해제") if args.clear and out["changed"] else ""
    _emit(args, {"ok": True, **out},
          f"{args.scope}: {'decision wait' if out['decision'] else 'cleared'}" + tail)
    return 0


@_run
def _cmd_hold(args) -> int:
    out = milestone.hold(_board(args), args.spec, args.scope, args.reason,
                         release=args.release, by=args.by)
    tail = _released(args, out, "hold 해제") if args.release and out["changed"] else ""
    _emit(args, {"ok": True, **out},
          f"{args.scope}: {'held' if out['held'] else 'released'}"
          + ("" if out["changed"] else " (unchanged)") + tail
          + (f"\nstill waiting on a decision (label {milestone.LABEL_DECISION}), "
             f"not released by hold: {out['clear']}" if out.get("decision_wait") else ""))
    return 0


@_run
def _cmd_outside(args) -> int:
    if args.check:
        if args.paths or args.reason:
            raise milestone.MilestoneError("outside --check takes no --paths/--reason")
        out = milestone.allowlist_check(_board(args), args.spec, args.scope)
        _emit(args, {"ok": out["result"] == "clear", **out},
              f"{args.scope}: {out['result']}"
              + (f" ({out['why']})" if out.get("why") else ""))
        return 0 if out["result"] == "clear" else 1
    if not args.paths or not args.reason:
        raise milestone.MilestoneError("outside: --paths and --reason are required (or --check)")
    paths = [p for part in args.paths for p in part.replace(",", " ").split()]
    out = milestone.outside(_board(args), args.spec, args.scope, paths, args.reason,
                            excluded=args.excluded, by=args.by)
    _emit(args, {"ok": out["result"] == "recorded", **out},
          f"{args.scope}: {out['result']}"
          + (f" ({out['why']})" if out.get("why") else "")
          + "".join(f"\nwarning: {w}" for w in out.get("warnings", [])))
    return 0 if out["result"] == "recorded" else 1


@_run
def _cmd_adopt(args) -> int:
    commits = [c for part in args.commits for c in part.replace(",", " ").split()]
    out = milestone.adopt(_board(args), args.spec, args.scope, commits, by=args.by)
    _emit(args, {"ok": True, **out},
          f"{args.scope}: adopt {' '.join(out['adopted'])} (by {out['by']})")
    return 0


@_run
def _cmd_confirm(args) -> int:
    out = milestone.request_confirm(_board(args), args.spec, args.head)
    play = out["play"]
    # Open verify items warn and never refuse (claunch-hj97k.2).
    warn = (f"\nwarning: {play['open']} verify item(s) still open -- the check is "
            "requested anyway ('claunch milestone verify list')"
            if play["state"] == "open" else "")
    _emit(args, {"ok": True, **out},
          f"{out['check']}: " + ("requested" if out["requested"] else "already requested")
          + f"\n{play['line']}" + warn)
    return 0


@_run
def _cmd_check(args) -> int:
    """The play check's request record (read only). There is no verb that
    approves: approval is a person's, on the dashboard's Fleet card."""
    rec = milestone.check_request(_board(args), args.spec)
    if rec is None:
        raise milestone.MilestoneError(f"milestone {args.spec} has no play check")
    _emit(args, {"ok": True, "step": rec, "approve": milestone.APPROVE_WHERE},
          f"{rec['check']}: {rec['state']} — 통합 {rec['integration_head'][:12] or '-'} · "
          f"master {rec['master_head'][:12] or '-'} · build {rec['build']['state']}\n"
          f"play (요청 시점): {rec['requested_play']['line'] or '-'}\n"
          f"play (현재): {rec['play_now']['line'][len('- play: '):]}\n"
          f"{milestone.APPROVE_WHERE}")
    return 0


@_run
def _cmd_planner(args) -> int:
    board = _board(args)
    if not args.set and not args.add:
        epic = milestone.find_epic(board, args.spec)
        planner = milestone.planner_of(board, epic["id"])
        _emit(args, {"ok": True, "epic": epic["id"], "planner": planner},
              "\n".join(f"{k}: {planner.get(k, '')}" for k in milestone.PLANNER_EDITABLE))
        return 0
    changes = {}
    for item in args.set:
        key, sep, value = item.partition("=")
        if not sep:
            raise milestone.MilestoneError(f"--set {item!r}: write key=value")
        changes[key.strip()] = value
    adds = {}
    for item in args.add:
        key, sep, value = item.partition("=")
        if not sep:
            raise milestone.MilestoneError(f"--add {item!r}: write key=glob[,glob...]")
        adds[key.strip()] = value
    out = milestone.set_planner(board, args.spec, changes, by=args.by, add=adds,
                                why=args.why, discretion=args.discretion)
    _emit(args, {"ok": True, **out},
          f"{out['epic']}: " + (", ".join(f"{c['key']} changed" for c in out["changed"])
                                or "no change"))
    return 0


@_run
def _cmd_worktree(args) -> int:
    board = _board(args)
    epic = milestone.find_epic(board, args.spec)
    planner = milestone.planner_of(board, epic["id"])
    # The batch starts here: its landing mode is fixed on the epic now, and a
    # new integration branch is cut from that mode's base master (in pr mode
    # the remote's after a fetch, gds6-4e7m CONTRACT v1 addendum).
    landing = milestone.fix_landing_mode(board, args.spec)
    start = (milestone.base_master(planner, "pr")["sha"]
             if landing["mode"] == "pr" else "")
    out = milestone.ensure_worktree(planner, args.dir, start=start)
    out["landing"] = landing
    _emit(args, {"ok": True, **out}, f"{out['worktree']} {out['branch']} {out['head']} "
                                     f"(landing {out['landing']['mode']})")
    return 0


@_run
def _cmd_build(args) -> int:
    out = milestone.build(_board(args), args.spec, worktree=args.worktree,
                          timeout=args.timeout)
    _emit(args, {"ok": out["result"] != "failed", **out},
          f"build {out['result']}" + (f" ({out['kind']})" if out.get("kind") else "")
          + f" @ {out['head']}")
    return 1 if out["result"] == "failed" else 0


@_run
def _cmd_land(args) -> int:
    out = milestone.land(_board(args), args.spec, worktree=args.worktree,
                         scratch=os.environ.get("CLAUNCH_SCRATCH") or None,
                         new_pr=args.new_pr)
    line = f"{out['mode']}: {out['result']}"
    if out.get("master"):
        line += f" master {out['master']}"
    if out.get("url"):
        line += f" {out['url']}"
    if out.get("push_pending") is not None:
        line += f" (push pending: {out['push_pending']} commits)"
    if out.get("why"):
        line += f" ({out['why']})"
    _emit(args, {"ok": out["result"] == "landed", **out}, line)
    return 0 if out["result"] in ("landed", "pr-open") else 1


@_run
def _cmd_freeze(args) -> int:
    out = milestone.freeze(_board(args), args.spec, by=args.by, session=_caller_session())
    _emit(args, {"ok": out["result"] == "frozen", **out},
          f"freeze {out['result']}" + (f": frozen {len(out['frozen'])}, already "
                                       f"{len(out['already'])}" if out["result"] == "frozen"
                                       else f" {out.get('status') or out.get('why') or ''}"))
    return 0 if out["result"] == "frozen" else 1


@_run
def _cmd_base(args) -> int:
    board = _board(args)
    epic = milestone.find_epic(board, args.spec)["id"]
    planner = milestone.planner_of(board, epic)
    mode = milestone.landing_mode(board, epic, planner)
    out = milestone.base_master(planner, mode["mode"], fetch=not args.no_fetch)
    _emit(args, {"ok": True, **out, "source": mode["source"]},
          f"{out['mode']}: {out['ref']} {out['sha']}")
    return 0


def _cmd_gds6(args) -> int:
    """Planner contract v2 calls (claunch-n73rk): gds6-worker's exit codes,
    over HTTP, with the epic's planner block as the connection."""
    from . import milestone_gds6, permissions
    from .cli_spec import _actor
    if args.op == "pred-override":
        return _cmd_pred_override(args)
    if getattr(args, "sub", "") and args.op != "decision":
        print(f"error: {args.op} takes no {args.sub!r}", file=sys.stderr)
        return milestone_gds6.EXIT["usage"]
    # decision answer takes the number the card shows (1 is the first option) and
    # sends gds6's ordinal, which counts from 0; decision new takes label=proposal.
    chosen, pairs = None, []
    if args.op == "decision" and args.sub == "answer" and args.option:
        if len(args.option) != 1 or not args.option[0].isdigit() or int(args.option[0]) < 1:
            print("error: decision answer takes one --option <number>, the number the card "
                  "shows (1 is the first)", file=sys.stderr)
            return milestone_gds6.EXIT["usage"]
        chosen = int(args.option[0]) - 1
    if args.op == "decision" and args.sub == "new":
        for text in args.option:
            label, sep, proposal = text.partition("=")
            if not sep or not label.strip() or not proposal.strip():
                print(f"error: --option {text!r} is not label=proposal", file=sys.stderr)
                return milestone_gds6.EXIT["usage"]
            pairs.append((label.strip(), proposal.strip()))
    if args.op == "export":
        # Before any request leaves: gds6 records the export, so an agent is
        # refused here by the permissions table (milestone.export, default deny).
        allowed, why = permissions.allows("milestone.export", _actor())
        if not allowed:
            print(f"error: {why}", file=sys.stderr)
            return 9
    if args.op == "reject" and args.apply:
        # The write half of reject: the same default as the decision verbs. The preview only reads.
        allowed, why = permissions.allows("milestone.reject", _actor())
        if not allowed:
            print(f"error: {why}", file=sys.stderr)
            return 9
    if args.op == "decision" and args.sub in ("answer", "new"):
        # Both write to the real gds6 plane: the same default as export (deny for an agent).
        allowed, why = permissions.allows(f"milestone.decision.{args.sub}", _actor())
        if not allowed:
            print(f"error: {why}", file=sys.stderr)
            return 9
    try:
        board = _board(args)
        planner = milestone.planner_of(board, milestone.find_epic(board, args.spec)["id"])
    except milestone.MilestoneError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return milestone_gds6.EXIT["usage"]
    if args.op == "design" and args.frame:
        held = _design_prereq_gate(board, args.spec, args.frame)
        if held is not None:
            return held
        _design_external_sync(board, args.spec, args.frame, planner)
    opts = {"frame": args.frame, "branch": args.branch, "root": args.root,
            "remote": args.remote, "sha": args.sha,
            "stage": args.stage, "run": args.run, "timeout": args.timeout,
            "poll": args.poll, "milestone": args.milestone, "out": args.out,
            "server": args.server, "frames": args.frames,
            "drop_unincluded": args.drop_unincluded,
            "sub": args.sub, "decision": args.decision, "chosen": chosen,
            "revision": args.revision, "ref": args.ref, "question": args.question,
            "options": pairs, "rules": list(args.rule),
            "feedback": args.feedback, "keep": args.keep, "round": args.round,
            "apply": args.apply, "json": getattr(args, "json", False),
            "ensure": getattr(args, "ensure", False), "ensure_wait": getattr(args, "ensure_wait", 0.0),
            "session": args.session or os.environ.get("CLAUNCH_SESSION", "")}
    return milestone_gds6.run(args.op, planner, opts, print,
                              lambda line: print(line, file=sys.stderr),
                              session=_caller_session())


def _caller_session() -> str:
    """The session this command runs for: its caller's ``CLAUNCH_SESSION``
    (:func:`request_context.session`), ``""`` in a person's shell. The CLI is
    the agent's entry point, so it is the one that names the session; the
    gds6 clients only carry what they are given (claunch-px83d)."""
    from . import request_context
    return request_context.session()


def _design_prereq_gate(board, spec: str, frame: str) -> Optional[int]:
    """Before ``gds6 design``: the board's prerequisites of the scope against
    gds6's (claunch-1spa0, :func:`milestone.prereq_mismatch`). A mismatch
    prints what differs and what a person does, records it on the scope
    (once per distinct text) and answers
    :data:`milestone.EXIT_PREREQ_MISMATCH` with nothing sent to gds6. A
    comparison that could not be made -- gds6 did not answer, or the board
    read failed (``board_error``) -- is a warning line and the design goes
    on (None)."""
    try:
        got = milestone.prereq_mismatch(board, spec, frame)
    except Exception as exc:  # noqa: BLE001 -- cannot compare: the design goes on
        got = {"state": "board_error", "error": str(exc) or type(exc).__name__, "notes": []}
    for note in got.get("notes") or []:
        print(f"선행 대조: {note}", file=sys.stderr)
    if got["state"] != "mismatch":
        if got["state"] != "ok":
            print(f"warning: 설계 전 선행 대조를 하지 못했다({got['state']}) — 설계는 "
                  f"진행한다: {got.get('error') or '-'}", file=sys.stderr)
        return None
    text = milestone.mismatch_text(spec, got)
    print(text)
    sid = got["scope"]
    try:
        last = [c for c in milestone._comments(board, sid)
                if c.startswith(milestone.PREREQ_MISMATCH)]
        if not last or last[-1] != text:
            board.comment(sid, text)
    except milestone.MilestoneError as exc:
        print(f"warning: {sid} 에 {milestone.PREREQ_MISMATCH} 코멘트를 남기지 못했다: {exc}",
              file=sys.stderr)
    return milestone.EXIT_PREREQ_MISMATCH


def _design_external_sync(board, spec: str, frame: str, planner: dict) -> None:
    """Before ``gds6 design``, after the prerequisite gate: the external
    prerequisites' states gds6 holds brought to the board's (claunch-uxf8y,
    :func:`milestone_unlock.sync_external_states`). Never holds the design:
    a failure, whole or per prerequisite, is a warning line."""
    from . import milestone_gds6, milestone_unlock as mu, planner_scheduler as ps
    try:
        # The session header and the caller must name the same session
        # (claunch-px83d): both come from the CLI's caller.
        sess = _caller_session()
        rows = mu.sync_external_states(board, spec, frame,
                                       conn=milestone_gds6.connection(planner, sess),
                                       caller=ps.caller_name(sess))
    except Exception as exc:  # noqa: BLE001 -- cannot sync: the design goes on
        print(f"warning: 외부 선행 상태를 맞추지 못했다 — 설계는 진행한다: "
              f"{exc or type(exc).__name__}", file=sys.stderr)
        return
    for r in rows:
        if r["result"] == "updated":
            print(f"외부 선행 {r['issue']}: gds6 상태를 {r['state']} 로 갱신했다"
                  f" ({r.get('action_id') or '-'})", file=sys.stderr)
        elif r["result"] == "not_recorded":
            print(f"warning: 외부 선행 {r['issue']} 이 gds6 에 기록되어 있지 않다 — "
                  f"`claunch milestone dep add <scope> {r['issue']} --spec {spec} --reason ...`"
                  " 로 기록한다. 설계는 진행한다", file=sys.stderr)
        elif r["result"] == "failed":
            print(f"warning: 외부 선행 {r['issue']} 상태를 맞추지 못했다 — 설계는 진행한다: "
                  f"{r.get('error') or '-'}", file=sys.stderr)
        if r.get("error") and r["result"] == "updated":
            print(f"warning: {r['error']}", file=sys.stderr)


#: Exit codes of ``gds6 pred-override`` (claunch-smu29). 4 is a predecessor
#: cycle gds6 refused; the other codes match the unlock verb's.
PRED_EXIT = {"ok": 0, "refused": 1, "unreachable": 2, "cycle": 4, "usage": 64}


def _cmd_pred_override(args) -> int:
    """Flip or remove a frame's predecessor on gds6, or revert such a write
    (claunch-smu29). A write is a dry run unless ``--apply`` is given. Exit 0
    done, 1 refused, 2 unreachable, 4 gds6 refused a predecessor cycle
    (``cycle_path`` is printed), 64 usage."""
    from . import milestone_gds6, milestone_unlock as mu, planner_scheduler as ps
    from .planner_http import Refused, Unreachable

    def fail(result: str, msg: str, **extra) -> int:
        if args.json:
            print(json.dumps({"ok": False, "result": result, "error": msg, **extra},
                             ensure_ascii=False, indent=2))
        print(f"{result}: {msg}", file=sys.stderr)
        return PRED_EXIT[result]

    if args.sub not in ("", "revert"):
        return fail("usage", f"pred-override takes 'revert' or nothing, not {args.sub!r}")
    if not args.reason.strip():
        return fail("usage", "pred-override: --reason is required")
    try:
        board = _board(args)
        planner = milestone.planner_of(board, milestone.find_epic(board, args.spec)["id"])
        sess = _caller_session()
        conn = milestone_gds6.connection(planner, sess)
    except (milestone.MilestoneError, milestone_gds6.Usage) as exc:
        return fail("usage", str(exc))
    caller = ps.caller_name(sess)
    try:
        if args.sub == "revert":
            if not args.action:
                return fail("usage", "pred-override revert: --action <id> is required")
            if args.apply or args.mode or args.pred or args.frame:
                return fail("usage", "pred-override revert takes only --action and --reason")
            out = ps.revert(conn, args.action, caller=caller, reason=args.reason,
                            request_id=args.request_id)
            _emit(args, {"ok": True, "result": "reverted", **out},
                  f"reverted {args.action}")
            return PRED_EXIT["ok"]
        if not args.frame or not args.pred or not args.mode:
            return fail("usage", "pred-override: --frame, --pred and --mode are required")
        frame = _scope_frame(board, args.spec, args.frame, mu)
        pred = _scope_frame(board, args.spec, args.pred, mu)
        dry = not args.apply
        out = ps.pred_override(conn, frame, pred, args.mode, caller=caller,
                               reason=args.reason, request_id=args.request_id, dry_run=dry)
    except Refused as exc:
        if ps.code_of(exc) == "cycle":
            body = exc.body if isinstance(exc.body, dict) else {}
            path = body.get("cycle_path") or []
            return fail("cycle", f"gds6 refused a predecessor cycle: "
                        f"{' -> '.join(str(p) for p in path) or '(no cycle_path)'}",
                        cycle_path=path, body=exc.body)
        code_ = ps.code_of(exc)
        return fail("refused", f"{exc}" + (f" [{code_}]" if code_ else ""),
                    code=code_, body=exc.body)
    except Unreachable as exc:
        return fail("unreachable", str(exc) or "no answer")
    except ValueError as exc:
        return fail("usage", str(exc))
    except milestone.MilestoneError as exc:
        return fail("refused", str(exc))
    head =("dry run (nothing written)" if dry
            else f"{args.mode} written {out.get('action_id') or ''}".rstrip())
    lines = [f"{head}: {args.mode} {args.pred} on {args.frame} "
             f"(request_id {out.get('request_id')})",
             f"before: {json.dumps(out.get('before'), ensure_ascii=False)}",
             f"after: {json.dumps(out.get('after'), ensure_ascii=False)}"]
    if out.get("cycles"):
        lines.append(f"cycles: {json.dumps(out['cycles'], ensure_ascii=False)}")
    _emit(args, {"ok": True, "result": "dry_run" if dry else "written", **out}, "\n".join(lines))
    return PRED_EXIT["ok"]


def _scope_frame(board, spec: str, scope: str, mu) -> str:
    """The frame id of a scope id, or ``scope`` itself when it names no scope
    (a frame id given directly; gds6 answers 404 when it is unknown)."""
    try:
        return mu.target(board, spec, scope)["frame"] or scope
    except milestone.MilestoneError:
        return scope


def _cmd_unlock(args) -> int:
    """gds6 scheduler actions on a locked scope (claunch-6m94o): exit 0 done,
    1 refused (gds6 or the board), 2 unreachable, 3 outside the scheduler's
    discretion (nothing written: hold the scope and ask the user), 64 usage."""
    from . import milestone_gds6, milestone_unlock as mu, planner_scheduler as ps
    from .planner_http import Refused, Unreachable
    err = lambda line: print(line, file=sys.stderr)  # noqa: E731

    def fail(result: str, msg: str, **extra) -> int:
        if args.json:
            print(json.dumps({"ok": False, "result": result, "error": msg, **extra},
                             ensure_ascii=False, indent=2))
        err(f"{result}: {msg}")
        return mu.EXIT[result]
    try:
        board = _board(args)
        planner = milestone.planner_of(board, milestone.find_epic(board, args.spec)["id"])
        sess = _caller_session()
        conn = milestone_gds6.connection(planner, sess)
    except (milestone.MilestoneError, milestone_gds6.Usage) as exc:
        return fail("usage", str(exc))
    op, caller = args.op, ps.caller_name(sess)
    try:
        if op == "candidates":
            tgt = mu.target(board, args.spec, args.scope)
            if not tgt["frame"]:
                return fail("usage", f"{args.scope}: a direct scope has no planner frame")
            rows = ps.prereq_candidates(conn, tgt["frame"])
            for r in rows:
                r["scope"] = tgt["frames"].get(str(r.get("frame_id") or ""), "")
            _emit(args, {"ok": True, "scope": args.scope, "frame": tgt["frame"],
                         "candidates": rows},
                  "\n".join(f"{r.get('frame_id')} {r.get('scope') or '-'} "
                            f"{r.get('milestone')} #{r.get('position')} "
                            f"anchors {r.get('shared_anchors')} {r.get('title') or ''}".rstrip()
                            for r in rows)
                  or "no prereq candidates")
            return 0
        if op == "actions":
            frame = mu.target(board, args.spec, args.scope)["frame"] if args.scope else ""
            out = ps.actions(conn, frame_id=frame, run_id=args.run, limit=args.limit,
                             before=args.before)
            rows = out.get("actions") if isinstance(out.get("actions"), list) else []
            _emit(args, {"ok": True, **out},
                  "\n".join(f"{r.get('action_id')} {r.get('kind')} "
                            f"{r.get('frame_id') or r.get('run_id')} {r.get('caller')}"
                            f"{' reverted' if r.get('reverted') else ''}"
                            for r in rows if isinstance(r, dict))
                  + (f"\nnext: {out['next']}" if out.get("next") else "")
                  or "no actions")
            return 0
        if not args.reason:
            return fail("usage", f"{op}: --reason is required")
        if op == "stop":
            return _unlock_stop(args, board, conn, caller, sess, fail)
        if op == "revert":
            out = mu.revert(board, args.spec, args.scope, reason=args.reason, conn=conn,
                            approved_by=args.approved_by, caller=caller)
            effects = out["board"]["effects"]
            _emit(args, {"ok": True, **out},
                  f"{out['scope']}: {args.scope} reverted"
                  + (f" (board: {'; '.join(effects)})" if effects else ""))
            return 0
        out = mu.act(board, args.spec, op, args.scope, reason=args.reason, conn=conn,
                     after=args.after, milestone_arg=args.milestone, run=args.run,
                     approved_by=args.approved_by, request_id=args.request_id,
                     dry_only=args.dry_run, caller=caller,
                     notify=mu.mesh_notifier(os.environ.get("CLAUNCH_SESSION", "")))
    except mu.NeedsUser as exc:
        return fail("ask", str(exc), dry_run=exc.dry)
    except mu.BoardIncomplete as exc:
        # gds6 took the write: never call it again. Print what the board
        # still needs, the audit comment text first (limits and revert read it).
        if not args.json:
            print(f"gds6 written {exc.action_id}, board not -- run these "
                  f"'claunch beads' calls in order:")
            print("\n".join(f"  {p}" for p in exc.pending))
            print("audit comment text:\n" + exc.audit)
        return fail("refused", str(exc), gds6_written=True, action_id=exc.action_id,
                    pending=exc.pending, done=exc.done, audit=exc.audit, answer=exc.answer,
                    board=exc.board)
    except Unreachable as exc:
        return fail("unreachable", str(exc) or "no answer")
    except Refused as exc:
        return fail("refused", str(exc), code=ps.code_of(exc), body=exc.body)
    except ValueError as exc:   # a reason gds6 would refuse, a path outside the contract
        return fail("usage", str(exc))
    except milestone.MilestoneError as exc:
        return fail("refused", str(exc))
    if not out["written"]:
        _emit(args, {"ok": True, **out}, f"{args.scope}: {op} allowed (dry run, nothing written)")
        return 0
    ans = out["answer"]
    b = out["board"]
    lines = [f"{args.scope}: {ans.get('kind')} {ans.get('action_id')}"
             + (" — left the milestone" if out["milestone_changed"] else "")
             + (f" (board: {'; '.join(b['effects'])})" if b["effects"] else "")]
    if b.get("worker"):
        lines.append(f"worker {b['worker']} unassigned: {b.get('notified') or '-'}")
    for d in b.get("dependents") or []:
        lines.append(f"waited on it: {d.get('scope') or d.get('frame')}"
                     + (" (held)" if d.get("held") else ""))
    rec = out.get("prereqs")
    if rec:
        # claunch-1spa0 C2: the prerequisites a closed run held back. The
        # abandon is done either way; a failure here is reported, not undone.
        if rec.get("gds6") == "failed":
            err(f"warning: {args.scope}: 대기 중이던 gds6 선행 기록 실패 — {rec.get('error')} "
                "(abandon 은 끝났다; 사유를 확인하고 `claunch milestone dep add` 를 다시 부른다)")
        lines.append(f"pending prerequisites: gds6 {rec.get('gds6')}"
                     + (f" (open runs {', '.join(rec.get('open_runs') or [])})"
                        if rec.get("gds6") == "pending" else ""))
    _emit(args, {"ok": True, **out}, "\n".join(lines))
    return 0


def _cmd_dep(args) -> int:
    """``milestone dep add`` (claunch-1spa0 C2): exit 0 recorded, 1 refused,
    2 unreachable, 3 gds6 waits on an open run, 64 usage. ``dep sync``:
    :func:`_cmd_dep_sync`."""
    if args.op == "sync":
        return _cmd_dep_sync(args)
    from . import milestone_gds6, milestone_unlock as mu, planner_scheduler as ps
    from .planner_http import Refused, Unreachable
    err = lambda line: print(line, file=sys.stderr)  # noqa: E731

    def fail(result: str, msg: str, **extra) -> int:
        if args.json:
            print(json.dumps({"ok": False, "result": result, "error": msg, **extra},
                             ensure_ascii=False, indent=2))
        err(f"{result}: {msg}")
        return mu.DEP_EXIT[result]
    if not args.scope or not args.blockers:
        return fail("usage", "dep add: name the scope and the issues it waits on")
    if args.only or args.apply or args.expect:
        return fail("usage", "dep add: --scope, --apply and --expect are dep sync's")
    if not args.reason:
        return fail("usage", "dep add: --reason is required (who reads the audit asks why)")
    try:
        board = _board(args)
        planner = milestone.planner_of(board, milestone.find_epic(board, args.spec)["id"])
        sess = _caller_session()
        conn = milestone_gds6.connection(planner, sess)
    except (milestone.MilestoneError, milestone_gds6.Usage) as exc:
        return fail("usage", str(exc))
    try:
        out = mu.record_prereqs(board, args.spec, args.scope, args.blockers,
                                reason=args.reason, conn=conn, caller=ps.caller_name(sess),
                                request_id=args.request_id)
    except mu.DepRefused as exc:
        return fail("refused", str(exc), code=exc.code)
    except mu.BoardIncomplete as exc:
        if not args.json:
            print(f"gds6 written {exc.action_id}, board not -- run these "
                  f"'claunch beads' calls in order:")
            print("\n".join(f"  {p}" for p in exc.pending))
            print("audit comment text:\n" + exc.audit)
        return fail("refused", str(exc), gds6_written=True, action_id=exc.action_id,
                    pending=exc.pending, done=exc.done, audit=exc.audit)
    except Unreachable as exc:
        return fail("unreachable", f"{exc or 'no answer'} — nothing written")
    except Refused as exc:
        return fail("refused", str(exc), code=ps.code_of(exc), body=exc.body)
    except ValueError as exc:
        return fail("usage", str(exc))
    except milestone.MilestoneError as exc:
        return fail("refused", str(exc))
    line = (f"{args.scope}: board +{len(out['added'])} dep(s)"
            + (f" ({', '.join(out['added'])})" if out["added"] else "")
            + f"; gds6 {out['gds6']}")
    if out["gds6"] == "recorded":
        line += f" ({(out['answer'] or {}).get('action_id')}: after {' '.join(out['frames'])})"
    if out["plain"]:
        line += f"; no planner frame, board only: {' '.join(out['plain'])}"
    for e in out.get("external") or []:
        line += (f"\nexternal prerequisite {e['issue']}: state={e['state']} {e['result']}"
                 + (f" ({e['action_id']})" if e.get("action_id") else ""))
    if out["gds6"] == "pending":
        line += (f"\n{milestone.PREREQ_GDS6_PENDING}: open runs "
                 f"{', '.join(out['open_runs']) or '-'} — run this again once they are closed")
    _emit(args, {"ok": True, **out}, line)
    return mu.DEP_EXIT["pending"] if out["gds6"] == "pending" else 0


def _cmd_dep_sync(args) -> int:
    """``milestone dep sync`` (claunch-6dyse): the judgement, or with
    ``--apply`` the records, one line (``--json``: one JSON object) per
    scope as soon as it is done and a summary last. Exit codes are
    :mod:`milestone_dep_sync`'s ``EXIT_*``."""
    from . import milestone_dep_sync as ds, milestone_gds6, planner_scheduler as ps
    from .planner_http import Unreachable
    err = lambda line: print(line, file=sys.stderr)  # noqa: E731

    def out(value: dict) -> None:
        print(json.dumps(value, ensure_ascii=False), flush=True)

    def fail(result: str, msg: str, code: int) -> int:
        if args.json:
            out({"kind": "summary", "ok": False, "result": result, "error": msg, "exit": code})
        err(f"{result}: {msg}")
        return code
    if args.scope or args.blockers:
        return fail("usage", "dep sync takes no scope or blockers (use --scope)", ds.EXIT_USAGE)
    if args.apply and (not args.reason or not args.expect):
        return fail("usage", "dep sync --apply: --reason and --expect <digest> are required",
                    ds.EXIT_USAGE)
    if args.expect and not args.apply:
        return fail("usage", "dep sync: --expect goes with --apply", ds.EXIT_USAGE)
    try:
        board = _board(args)
        planner = milestone.planner_of(board, milestone.find_epic(board, args.spec)["id"])
        sess = _caller_session()
        conn = milestone_gds6.connection(planner, sess)
        caller = ps.caller_name(sess)
    except (milestone.MilestoneError, milestone_gds6.Usage) as exc:
        return fail("usage", str(exc), ds.EXIT_USAGE)

    def emit(row: dict) -> None:
        if args.json:
            out({"kind": "scope", **row})
        else:
            print(ds.apply_row_text(row), flush=True)
    try:
        if not args.apply:
            j = ds.judge(board, args.spec, conn=conn, caller=caller, scopes=args.only or None,
                         reason=args.reason)
            code = ds.judge_exit(j)
            if args.json:
                for r in j["rows"]:
                    out({"kind": "scope", **r})
                out({"kind": "summary", "ok": True, "applied": False, "state": j["state"],
                     "error": j["error"], "digest": j["digest"], **j["summary"], "exit": code})
            else:
                print(ds.judge_text(j))
            return code
        got = ds.apply(board, args.spec, conn=conn, reason=args.reason, expect=args.expect,
                       caller=caller, scopes=args.only or None, emit=emit)
    except ds.Usage as exc:
        return fail("usage", str(exc), ds.EXIT_USAGE)
    except ValueError as exc:
        return fail("usage", str(exc), ds.EXIT_USAGE)
    except Unreachable as exc:
        return fail("unreachable", str(exc) or "no answer", ds.EXIT_UNREACHABLE)
    j = got["judgement"]
    if got["result"] == "digest_mismatch":
        msg = (f"the judgement now is {j['digest']}, not {args.expect} — nothing written; "
               "judge again, show it, and apply the new digest")
        if not args.json:
            print(ds.judge_text(j))
        return fail("digest_mismatch", msg, got["exit"])
    if got["result"] == "unreachable":
        return fail("unreachable", f"gds6 prerequisites not read ({j['state']}): "
                                   f"{j['error'] or '-'} — nothing written", got["exit"])
    if args.json:
        out({"kind": "summary", "ok": not got["skipped"], "applied": True, "digest": j["digest"],
             "recorded": got["recorded"], "skipped": got["skipped"], **j["summary"],
             "exit": got["exit"]})
    else:
        print(f"기록 {len(got['recorded'])}범위, 건너뜀 {len(got['skipped'])}범위 "
              f"(digest {j['digest']})")
        if got["skipped"]:
            print("건너뛴 범위:")
            for s in got["skipped"]:
                print(f"  {s['scope']}: {s['result']}" + (f" {s['code']}" if s["code"] else "")
                      + (f" — {s['error']}" if s["error"] else ""))
    return got["exit"]


def _unlock_stop(args, board, conn: dict, caller: str, session: str, fail) -> int:
    """``unlock stop`` (claunch-px83d): gds6's judgement on stopping the
    scope's (or frame's) run, posted to ``--thread`` as the person's stop
    card. Nothing is stopped here: a session's call to gds6's stop is a
    judgement only, and the card's press is the person's. Exit 0 posted,
    1 refused (gds6: the run ended, no run; the daemon refused the post),
    2 gds6 or the daemon unreachable, 64 usage."""
    from . import daemon_client, milestone_unlock as mu, planner_scheduler as ps, thread_cards_gds6stop
    from .planner_http import Refused, Unreachable
    tid = str(args.thread or "").strip()
    if not tid:
        return fail("usage", "stop: --thread <th-id> is required (where the person's card goes)")
    if not args.scope:
        return fail("usage", "stop: name the scope (or frame id) whose run to stop")
    if getattr(args, "apply", False):
        return _unlock_stop_agent(args, board, conn, caller, session, fail, tid)
    if getattr(args, "notify", None):
        return fail("usage", "stop: --notify goes with --apply (the card path tells nobody)")
    try:
        out = mu.stop_judge(board, args.spec, args.scope, reason=args.reason, conn=conn,
                            caller=caller, run=args.run)
    except Unreachable as exc:
        return fail("unreachable", str(exc) or "no answer")
    except Refused as exc:
        return fail("refused", str(exc), code=ps.code_of(exc), body=exc.body)
    except ValueError as exc:
        return fail("usage", str(exc))
    except milestone.MilestoneError as exc:
        return fail("refused", str(exc))
    j = out["judgement"]
    ev = out["embed"][thread_cards_gds6stop.NAME].get("evidence") or {}
    text = (f"실행 중단 요청: {j.get('question') or out['run']}\n"
            f"근거: {args.reason}\n"
            f"되돌릴 수 없습니다. 아래 카드에서 사람이 눌러야 중단됩니다"
            f" ({ev.get('round_stage') or '?'} 단계 {ev.get('round')}회차, scan {ev.get('scan_id') or '-'}).")
    client, why = daemon_client.connect_with_diagnosis()
    if client is None:
        return fail("unreachable", f"cannot reach the claunch daemon: "
                                   f"{daemon_client.unreachable_reason(why)}", judgement=j)
    try:
        posted = client.post(f"/api/threads/{tid}/messages",
                             {"session": session, "text": text, "embeds": [out["embed"]]})
    except daemon_client.DaemonClientError as exc:
        return fail("refused", f"the stop card was not posted to {tid}: {exc}", judgement=j)
    mid = (posted.get("message") or {}).get("id") if isinstance(posted, dict) else None
    _emit(args, {"ok": True, "result": "posted", "thread": tid, "message": mid, **out},
          f"{out['scope'] or args.scope}: stop card for {out['run']} posted to {tid}"
          + (f" ({mid})" if mid else "") + " -- the person's press stops it")
    return 0


def _unlock_stop_agent(args, board, conn: dict, caller: str, session: str, fail,
                       tid: str) -> int:
    """``unlock stop --apply`` (claunch-5snza): the calling agent session
    stops the run itself (caller_kind agent, gds6-0qw1.78), with no card.
    Once gds6 has written the stop: a one-line report into ``--thread``,
    ``STOPPED`` on the scope's issue, and a notice to the waiting sessions
    (:func:`milestone_unlock.waiting_sessions`). The stop cannot be undone, so
    a step after it that fails is printed and does not change the exit. Exit 0
    stopped, 1 refused (409 job running/queued, stale, run_ended; 403 the
    permission is off) with nothing posted, 2 unreachable, 64 usage (no
    claunch session)."""
    from . import daemon_client, milestone_unlock as mu, permissions, planner_scheduler as ps
    from .cli_spec import _actor
    from .planner_http import Refused, Unreachable
    if not session:
        return fail("usage", "stop --apply: run it from a claunch session -- the stop is sent as "
                             "that agent session (CLAUNCH_SESSION is not set)")
    # gds6 cannot read claunch's permission table, so it is checked here,
    # before anything is sent (gds6-0qw1.78).
    allowed, why = permissions.allows("milestone.run.stop.agent", _actor())
    if not allowed:
        if args.json:
            print(json.dumps({"ok": False, "result": "denied", "error": why}, ensure_ascii=False, indent=2))
        print(f"error: {why}", file=sys.stderr)
        return 9
    try:
        out = mu.stop_apply(board, args.spec, args.scope, reason=args.reason, conn=conn,
                            caller=caller, run=args.run, request_id=args.request_id)
    except Unreachable as exc:
        return fail("unreachable", str(exc) or "no answer")
    except Refused as exc:
        code = ps.code_of(exc)
        exit_, meaning = ps.AGENT_STOP_REFUSALS.get(code, (1, ""))
        result = "usage" if exit_ == 64 else "refused"
        lost = ps.agent_stop_result(exc.body)["lost"] if code == "job_active" else None
        return fail(result, f"gds6 did not stop the run: {exc}" + (f" [{code}]" if code else "")
                    + (f" -- {meaning}" if meaning else ""),
                    code=code, body=exc.body, **({"lost": lost} if lost else {}))
    except ValueError as exc:
        return fail("usage", str(exc))
    except milestone.MilestoneError as exc:
        return fail("refused", str(exc))
    if not out["result"]["written"]:
        return fail("refused", f"gds6 answered without writing the stop of {out['run']}",
                    answer=out["answer"])
    report = mu.agent_stop_report(out, session, args.reason.strip())
    steps: dict = {"thread_post": "", "board": "", "notified": [], "not_notified": {}}
    client, why = daemon_client.connect_with_diagnosis()
    if client is None:
        steps["thread_post"] = f"failed: cannot reach the claunch daemon: {daemon_client.unreachable_reason(why)}"
    else:
        try:
            posted = client.post(f"/api/threads/{tid}/messages", {"session": session, "text": report})
            mid = (posted.get("message") or {}).get("id") if isinstance(posted, dict) else None
            steps["thread_post"] = f"posted {mid}" if mid else "posted"
        except daemon_client.DaemonClientError as exc:
            steps["thread_post"] = f"failed: {exc}"
    if out["scope"]:
        try:
            board.comment(out["scope"], mu.agent_stopped_text(out, session, args.reason.strip()))
            steps["board"] = "written"
        except Exception as exc:  # noqa: BLE001 -- the stop is written; the note is not
            steps["board"] = f"failed: {exc}"
    try:
        names = mu.waiting_sessions(board, out["scope"], session, args.notify)
    except Exception as exc:  # noqa: BLE001 -- the board could not be read: only --notify
        steps["board_read"] = f"failed: {exc}"
        names = [n for n in dict.fromkeys(args.notify) if n and n != session]
    notice = mu.notice_text(out, session)
    for name in names:
        if client is None:
            steps["not_notified"][name] = "the claunch daemon is unreachable"
            continue
        try:
            client.post(f"/api/sessions/{name}/deliver", {"text": notice, "defer": True})
            steps["notified"].append(name)
        except daemon_client.DaemonClientError as exc:
            steps["not_notified"][name] = str(exc)
    lines = [report,
             f"thread {tid}: {steps['thread_post']}",
             f"STOPPED on {out['scope']}: {steps['board']}" if out["scope"] else
             "STOPPED: no scope named, no issue note",
             "notified: " + (", ".join(steps["notified"]) or "nobody")]
    lines += [f"not notified: {n} ({w})" for n, w in steps["not_notified"].items()]
    _emit(args, {"ok": True, "result": "stopped", "thread": tid, "run": out["run"],
                 "scope": out["scope"], "frame": out["frame"], "stop": out["result"],
                 "answer": out["answer"], "report": report, **steps},
          "\n".join(lines))
    return 0


def _cmd_reconcile(args) -> int:
    """The board against gds6's milestone placement (claunch-zgrbz): exit 0
    every scope matches (or was made to), 1 a board write failed, 2 gds6
    unreachable, 64 usage."""
    from . import milestone_gds6, milestone_unlock as mu
    from .planner_http import Refused, Unreachable

    def fail(result: str, msg: str) -> int:
        if args.json:
            print(json.dumps({"ok": False, "result": result, "error": msg},
                             ensure_ascii=False, indent=2))
        print(f"{result}: {msg}", file=sys.stderr)
        return mu.EXIT[result]
    try:
        board = _board(args)
        planner = milestone.planner_of(board, milestone.find_epic(board, args.spec)["id"])
        conn = milestone_gds6.connection(planner, _caller_session())
    except (milestone.MilestoneError, milestone_gds6.Usage) as exc:
        return fail("usage", str(exc))
    try:
        out = mu.reconcile(board, args.spec, conn=conn, dry_run=args.dry_run,
                           notify=None if args.dry_run else
                           mu.mesh_notifier(os.environ.get("CLAUNCH_SESSION", "")))
    except Unreachable as exc:
        return fail("unreachable", str(exc) or "no answer")
    except (Refused, ValueError, milestone.MilestoneError) as exc:
        return fail("refused", str(exc))
    lines = []
    for e in out["moved"]:
        lines.append(f"{e['scope']} → {(e.get('to') or {}).get('key') or e['effects'][0]}"
                     f": {'; '.join(e['effects'])}"
                     + (f" — worker {e['worker']}: {e.get('notified') or '-'}"
                        if e.get("worker") else ""))
    lines += [f"{e['scope']}: back in {out['milestone']}" for e in out["restored"]]
    lines += [f"{e['scope']} supersedes {e['supersedes']}" for e in out["linked"]]
    lines += [f"error {e['scope']}: {e['error']}"
              + (" (predicted)" if e.get("predicted") else "") for e in out["errors"]]
    _emit(args, {"ok": not out["errors"], **out},
          ("(dry run) " if args.dry_run else "")
          + ("\n".join(lines) or f"board matches gds6 for {out['milestone']}"))
    return 1 if out["errors"] else 0


@_run
def _cmd_request(args) -> int:
    """One user addition request (claunch-pirmt): ``open`` records it once,
    ``confirm`` the requester's in/out answer (in: a direct scope, no gds6
    frame), ``poll`` ends an unanswered one at the deadline, ``end`` cancels
    or withdraws it, ``list`` reads them all."""
    board = _board(args)
    op = args.op
    kw = {"deadline_hours": args.deadline_hours}
    if op == "list":
        rows = milestone.requests(board, args.spec, **kw)
        _emit(args, {"ok": True, "requests": rows},
              "\n".join(f"{r['key']} {r['state']}{' expired' if r['expired'] else ''} "
                        f"{r['how'] or ''} {r['scope'] or ''}".rstrip() for r in rows)
              or "no requests")
        return 0
    if op == "open":
        out = milestone.open_request(board, args.spec, text=args.text, thread=args.thread,
                                     by=args.by, key=args.key)
        _emit(args, {"ok": True, **out},
              f"{out['key']}: {'opened' if out['opened'] else 'on the epic already'} "
              f"({out['request']['state']})")
        return 0
    if not args.key:
        raise milestone.MilestoneError(f"request {op}: --key is required")
    if op == "confirm":
        if args.verdict not in ("in", "out"):
            raise milestone.MilestoneError("request confirm: --verdict in or out")
        out = milestone.confirm_request(board, args.spec, args.key, args.verdict,
                                        title=args.title, paths=args.paths or [],
                                        frame=args.frame, reason=args.reason)
    elif op == "poll":
        out = milestone.poll_request(board, args.spec, args.key, **kw)
    else:  # end
        out = milestone.end_request(board, args.spec, args.key, args.how,
                                    reason=args.reason)
        out = {**out, "result": args.how if out["ended"] else "ended"}
    _emit(args, {"ok": True, **out},
          f"{args.key}: {out['result']}" + (f" -- {out['notice']}" if out.get("notice") else ""))
    return 0


#: ``verify waive`` refused by the permissions table (an agent; nothing written).
WAIVE_REFUSED = 9


@_run
def _cmd_verify(args) -> int:
    board = _board(args)
    if args.verify_cmd == "list":
        items = milestone.verify_items(board, args.spec, everything=args.all)
        _emit(args, {"ok": True, "items": items, "open": sum(i["open"] for i in items)},
              "\n".join(f"{i['id']} [{i['state']}] {i['method']} -- {i['what']}"
                        + (f" (followup {', '.join(i['followups'])})" if i["followups"] else "")
                        for i in items) or "(no open verify item)")
        return 0
    if args.verify_cmd == "record":
        out = milestone.record_verify(
            board, args.spec, args.item, args.result, head=args.head,
            evidence=milestone.evidence_text(args.evidence),
            paths=args.paths or [], by=args.by)
        _emit(args, {"ok": True, **out},
              f"{args.item}: {out['result']}"
              + (" (repeat, nothing written)" if out.get("repeat") else "")
              + (f" -> followup {out['followup']}" if out.get("followup") else ""))
        return 0
    if args.verify_cmd == "target":
        out = milestone.play_check_target(board, args.spec)
        _emit(args, {"ok": True, **out},
              f"head {out['head'] or '(none)'} build {out['build'] or '-'} "
              f"open {out['open']} command {out['command'] or '(none: not-run)'}"
              + ("" if out["ready"] and not out["why"] else f" -- {out['why']}"))
        return 0
    if args.verify_cmd == "start":
        out = milestone.verify_start(board, args.spec, head=args.head)
        _emit(args, {"ok": True, **out},
              f"{out['head'][:12]}: " + ("started" if out["started"]
                                         else f"{out['checked']} already ({out['run'] or 'no run line'})"))
        return 0
    if args.verify_cmd == "checkout":
        out = milestone.verify_checkout(board, args.spec, head=args.head, path=args.path)
        _emit(args, {"ok": True, **out},
              f"{out['worktree']} {out['branch']} @ {out['head'][:12]}"
              + (" (created)" if out["created"] else " (moved)" if out["moved"] else ""))
        return 0
    if args.verify_cmd == "run":
        out = milestone.run_play_check(board, args.spec, worktree=args.worktree,
                                       out=args.out, timeout=args.timeout)
        _emit(args, {"ok": True, **out},
              f"{out['result']}" + (f": status {out['status']} exit {out['exit']} -> "
                                    f"{out['out']}" if out["result"] == "ran"
                                    else f" -- {out['why']}"))
        return 0
    if args.verify_cmd == "judge":
        with open(args.result, encoding="utf-8") as fh:
            result = milestone.read_play_check(fh.read())
        out = milestone.judge_and_record(board, args.spec, result, head=args.head,
                                         post=args.post, record=args.record, by=args.by)
        _emit(args, {"ok": not out["errors"], **out},
              milestone.play_check_line(out)
              + "".join(f"\nerror: {e['item']}: {e['error']}" for e in out["errors"]))
        return 1 if out["errors"] else 0
    if args.verify_cmd == "next":
        out = milestone.verify_next(board, args.spec, fail_limit=args.fail_limit,
                                    head=args.head, sent=args.sent)
        if out["stale"]:
            _emit(args, {"ok": True, **out},
                  f"wait: stale reply @ {out['head']} (sent @ {out['sent']})")
            return 0
        _emit(args, {"ok": True, **out},
              f"{out['next']}: open {out['open']}, failed {len(out['failed'])}, "
              f"over limit {len(out['over_limit'])}, follow-up open "
              f"{len(out['followup_open'])}")
        return 0
    from . import permissions
    from .cli_spec import _actor
    allowed, why = permissions.allows("milestone.verify.waive", _actor())
    if not allowed:
        if args.json:
            print(json.dumps({"ok": False, "error": why, "refused": "permissions"},
                             ensure_ascii=False))
        print(f"error: {why}", file=sys.stderr)
        return WAIVE_REFUSED
    out = milestone.waive_verify(board, args.spec, args.item, why=args.why, by=args.by)
    _emit(args, {"ok": True, **out}, f"{args.item}: waived"
          + ("" if out["waived"] else " already (nothing written)"))
    return 0


def register(sub) -> None:
    p = sub.add_parser(
        "milestone",
        help="the milestone scheduler's board and merge steps (docs/milestone.md)")
    msub = p.add_subparsers(dest="milestone_cmd", required=True)

    def verb(name, func, helptext):
        s = msub.add_parser(name, help=helptext)
        s.add_argument("--spec", required=True,
                       help="the milestone spec's name (its epic is spec:<name>:milestone)")
        s.add_argument("--board", default="",
                       help="a directory inside the repository whose board holds "
                            "the milestone (default: the current directory)")
        s.add_argument("--json", action="store_true")
        s.set_defaults(func=func)
        return s

    verb("epic", _cmd_epic, "the milestone epic and its recorded planner block")
    vp = msub.add_parser(
        "verify", help="the verify items of merged scopes: list, record a play check's "
                       "result, the verifier's target/checkout/run/judge, the "
                       "scheduler's next, or waive one (a person's; exit 9 when the permissions "
                       "table refuses it)")
    vsub = vp.add_subparsers(dest="verify_cmd", required=True)

    def vverb(name, helptext):
        s = vsub.add_parser(name, help=helptext)
        s.add_argument("--spec", required=True,
                       help="the milestone spec's name (its epic is spec:<name>:milestone)")
        s.add_argument("--board", default="",
                       help="a directory inside the repository whose board holds "
                            "the milestone (default: the current directory)")
        s.add_argument("--json", action="store_true")
        s.set_defaults(func=_cmd_verify)
        return s

    s = vverb("list", "the open verify items (open, or failed with its follow-up): "
                      "item id, scope, method, merge sha, state")
    s.add_argument("--all", action="store_true", help="the verified and waived ones too")
    s = vverb("record", "record a play check: passed (PLAY VERIFIED) or failed (a play "
                        "failure on the scope, uncounted, and a follow-up direct scope)")
    s.add_argument("item", help="<scope>:<merge sha, 7>:v<n>")
    s.add_argument("--result", required=True, choices=milestone.VERIFY_RESULTS)
    s.add_argument("--head", required=True,
                   help="the integration HEAD the check ran on")
    s.add_argument("--evidence", required=True,
                   help="what the check showed: text, or a file (its last "
                        f"{milestone.EVIDENCE_LINES} lines go on the board)")
    s.add_argument("--paths", nargs="*", default=[],
                   help="failed: the follow-up's allowlist when the scope records none")
    s.add_argument("--by", default=os.environ.get("CLAUNCH_SESSION", ""))
    s = vverb("waive", "a person takes a verify item out of the play check "
                       "(PLAY WAIVED); refused to an agent by permissions "
                       "milestone.verify.waive (exit 9)")
    s.add_argument("item", help="<scope>:<merge sha, 7>:v<n>")
    s.add_argument("--why", required=True)
    s.add_argument("--by", required=True, help="the person who waives it (recorded)")
    vverb("target", "the verifier's target: the integration HEAD (ready only with "
                    "ENGINE BUILD passed there when the epic has a build_command), the "
                    "epic's play_check_command (none: not-run) and the open items")
    s = vverb("start", "the verifier takes a request: PLAY CHECK STARTED @ <head> on the "
                       "epic unless that HEAD has a STARTED or RUN line (checked: run means "
                       "the result is on the board; do not run again)")
    s.add_argument("--head", required=True, help="the requested integration HEAD")
    s = vverb("checkout", "the verifier's own checkout (branch milestone/<spec>-verify) "
                          "moved to the target HEAD")
    s.add_argument("--head", required=True, help="the full SHA (verify target)")
    s.add_argument("--path", default="",
                   help="default: <repo worktrees dir>/milestone-<spec>-verify")
    s = vverb("run", "run the epic's play_check_command in the verify checkout and "
                     "write its result JSON ({exec} becomes --exec per open dump item)")
    s.add_argument("--worktree", required=True, help="the verify checkout")
    s.add_argument("--out", required=True, help="where the result JSON goes")
    s.add_argument("--timeout", type=int, default=4 * 3600)
    s = vverb("judge", "read a play-check result JSON against the open items: exact "
                       "tests[].name match; timeout/no_tests/error/build_failed and a "
                       "result of another HEAD confirm nothing (exit 1: a record refused)")
    s.add_argument("--result", required=True, help="the result JSON file")
    s.add_argument("--head", required=True, help="the target HEAD")
    s.add_argument("--post", action="store_true",
                   help="leave PLAY CHECK RUN @ <head> on the epic")
    s.add_argument("--record", action="store_true",
                   help="record each passed/failed automation item (verify record); "
                        "implies --post")
    s.add_argument("--by", default=os.environ.get("CLAUNCH_SESSION", ""))
    s = vverb("next", "where the scheduler goes after the check: ask (an item failed "
                      "--fail-limit times), dispatch (a play-of follow-up is open) or "
                      "confirm")
    s.add_argument("--fail-limit", type=int, default=3)
    s.add_argument("--head", default="",
                   help="the HEAD of the VERIFIED line that came back (with --sent)")
    s.add_argument("--sent", default="",
                   help="the HEAD the scheduler asked for: a reply about another HEAD is "
                        "stale (next: wait)")
    s = verb("state", _cmd_state, "what the scheduler does next: assign, wait, "
                                  "confirm or done")
    s.add_argument("--concurrency", type=int, default=milestone.DEFAULT_CONCURRENCY)
    s = verb("workers", _cmd_workers,
             "the scheduler's live workers classed idle/active/parked, and how many "
             "more its Fleet delegation allows with no card (claunch-rlta1)")
    s.add_argument("--session", default=os.environ.get("CLAUNCH_SESSION", ""),
                   help="the scheduler session (default: this one)")
    s.add_argument("--concurrency", type=int, default=milestone.DEFAULT_CONCURRENCY)
    verb("ready", _cmd_ready, "the fixed ready query (direct children only)")
    verb("check", _cmd_check, "the play check's request record: HEADs, build, scopes, "
                              "approval and result (read only; approval is the dashboard "
                              "Fleet card's)")
    s = verb("assign", _cmd_assign, "give one ready scope to one worker")
    s.add_argument("scope")
    s.add_argument("--to", required=True,
                   help="the worker session, or with --host that host's sub-lead")
    s.add_argument("--host", default="",
                   help="the machine the scope runs on when it is not the scheduler's "
                        "(claunch-u5ql1); --to is then its milestone-host-v2 sub-lead")
    s.add_argument("--by", default=os.environ.get("CLAUNCH_SESSION", ""))
    s.add_argument("--concurrency", type=int, default=milestone.DEFAULT_CONCURRENCY)
    s = verb("integrate", _cmd_integrate,
             "test integration HEAD + a worker result; merge and close only on pass")
    s.add_argument("scope")
    s.add_argument("--worktree", required=True,
                   help="the scheduler's worktree of the integration branch")
    s.add_argument("--branch", default="",
                   help="the integration branch (default: the planner's)")
    s.add_argument("--worker-sha", required=True)
    s.add_argument("--base-sha", required=True,
                   help="the commit the worker's design started from")
    s.add_argument("--partial", action="store_true",
                   help="the worker finished only part of the scope's function: "
                        "hold, never close")
    s.add_argument("--unverified", default="",
                   help="what the worker's machine could not check (no cmake/MSVC): "
                        "not partial -- merged, and named on MILESTONE MERGED for "
                        "the engine build")
    s.add_argument("--worker-ref", default="",
                   help="the scope branch the worker pushed (claunch-u5ql1): fetch it "
                        "from --remote and require its tip to be --worker-sha exactly "
                        "before anything else; without it the commit must already be "
                        "in this clone (a worker on this machine)")
    s.add_argument("--remote", default="",
                   help="the remote --worker-ref was pushed to (default: the planner's "
                        "remote, else origin)")
    s.add_argument("--verify", action="append", default=[], metavar="ITEM",
                   help="a verify item for the play check after the engine build "
                        "(repeatable): \"<what>::automation:<test>\", "
                        "\"<what>::dump:<command>\" or \"<what>::visual\"; written on "
                        "MILESTONE MERGED (claunch milestone verify list)")
    s.add_argument("--fixes", action="append", default=[], metavar="JOB",
                   help="this merge fixes the failed deferred build JOB (repeatable): "
                        "with hold_merges on it merges while that failure holds the "
                        "branch; an id that is no deferred build job is refused "
                        "(claunch-8nhve)")
    s.add_argument("--limit", type=int, default=milestone.DEFAULT_FAIL_LIMIT)
    s.add_argument("--timeout", type=int, default=3600)
    s = verb("deferred-clear", _cmd_deferred_clear,
             "a person lets go of a failed deferred build: its verdict moves to the job's "
             "history and DEFERRED CLEARED goes on its issue (claunch-8nhve)")
    s.add_argument("--job", required=True, help="the failed deferred build job")
    s.add_argument("--by", required=True, help="who clears it (goes on the board)")
    s.add_argument("--why", required=True, help="the grounds (goes on the board)")
    verb("awaiting-integrate", _cmd_awaiting_integrate,
         "one-off: put the awaiting-integrate label on every scope whose worker has "
         "reported and waits for integrate (candidate scopes)")
    s = verb("publish", _cmd_publish,
             "push one commit to the remote's scope branch and confirm the remote "
             "holds it (the worker's side of a result crossing hosts); never the "
             "base branch, the integration branch only with --integration")
    s.add_argument("--workdir", required=True, help="the clone or worktree holding the commit")
    s.add_argument("--branch", required=True, help="the branch on the remote")
    s.add_argument("--sha", default="", help="the commit (default: the workdir's HEAD)")
    s.add_argument("--remote", default="",
                   help="default: the planner's remote, else origin")
    s.add_argument("--integration", action="store_true",
                   help="the scheduler's publish of the integration branch "
                        "(fast-forward only) for workers on other hosts")
    s = verb("scope-checkout", _cmd_scope_checkout,
             "a worker's checkout of one scope: branch scope/<id> at --sha, reused "
             "wherever git has it registered, else made through claunch's worktree "
             "creation at <worktrees_dir>/sc/scope-<id> (claunch-l3pur.1, "
             "claunch-t9ska.3)")
    s.add_argument("--scope", required=True, help="the scope issue id")
    s.add_argument("--sha", required=True, help="the integration tip to start from")
    s.add_argument("--repo", default="",
                   help="this host's clone (default: the planner's repo)")
    s.add_argument("--scratch", default="",
                   help="default: $CLAUNCH_SCRATCH. No longer where the checkout goes "
                        "(CLAUNCH_WORKTREE_DIR moves every checkout); <scratch>/scope-<id> "
                        "is only looked at, a link there never followed")
    s.add_argument("--worker", default="",
                   help="use this worker's fixed checkout <worktrees_dir>/sc/w-<worker>, "
                        "reused for every scope: refused with exit 6 on uncommitted changes, "
                        "7 when the previous scope's HEAD is on no remote ref and not in the "
                        "integration branch; else switch -C and untracked files removed "
                        "(ignored build output kept) (claunch-xneb1.1)")
    s.add_argument("--remote", default="",
                   help="default: the planner's remote, else origin")
    s = verb("scope-prune", _cmd_scope_prune,
             "remove this session's scope checkouts whose scope is closed and whose "
             "HEAD is in the integration branch, through claunch's own removal "
             "(links removed as themselves, never followed; long paths; one retry); "
             "a changed one or one that cannot be told stays, with the reason. A worker's fixed "
             "checkout sc/w-<worker> is never removed (its scope is emptied); with none yet, "
             "the latest finished scope checkout is moved there instead. Exit 0: none left; 4: "
             "some kept; 5: some partial (files left; still registered, prune again)")
    s.add_argument("--repo", default="",
                   help="this host's clone (default: the planner's repo)")
    s.add_argument("--remote", default="",
                   help="default: the planner's remote, else origin")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--worker", default=None,
                   help="the worker whose fixed checkout sc/w-<worker> takes the latest "
                        "finished scope checkout when it has none (default: $CLAUNCH_SESSION; "
                        "'' for none)")
    s = verb("fail", _cmd_fail, "record one failure (defer at the limit), "
             "or --retract one counted wrongly")
    s.add_argument("scope")
    s.add_argument("--kind", default="", choices=[""] + sorted(milestone.FAILURE_KINDS))
    s.add_argument("--detail", default="")
    s.add_argument("--retract", action="store_true",
                   help="take one counted failure back (FAILURE RETRACTED; needs --why)")
    s.add_argument("--why", default="", help="the grounds of --retract")
    s.add_argument("--by", default=os.environ.get("CLAUNCH_SESSION", ""),
                   help="who retracts it (default: this session)")
    s.add_argument("--limit", type=int, default=milestone.DEFAULT_FAIL_LIMIT)
    s = verb("decision", _cmd_decision,
             "mark a scope as waiting on a planner decision (or --clear it)")
    s.add_argument("scope")
    s.add_argument("--url", default="", help="the planner's design screen")
    s.add_argument("--reason", default="",
                   help="what waits when it is not a planner question: a refused "
                        "design start (gds6-worker exit 6) or a packet on another base")
    s.add_argument("--clear", action="store_true")
    s = verb("hold", _cmd_hold,
             "hold a scope while a question to the user about it is open "
             "(no merge, close or assignment), or --release it")
    s.add_argument("scope")
    s.add_argument("--reason", default="", help="what the user is asked (required to hold)")
    s.add_argument("--release", action="store_true")
    s.add_argument("--by", default=os.environ.get("CLAUNCH_SESSION", ""))
    s = verb("outside", _cmd_outside,
             "check and record a worker's edit of files outside its packet "
             "allowlist: recorded unless excluded, in another in-progress "
             "scope's allowlist or that allowlist is not yet recorded (exit 1, "
             "nothing written); --check asks the reverse after design")
    s.add_argument("scope")
    s.add_argument("--paths", nargs="+",
                   help="the files outside the allowlist (space or comma separated)")
    s.add_argument("--reason", help="why the scope needs them")
    s.add_argument("--check", action="store_true",
                   help="after DESIGN: does this scope's allowlist cover a path another "
                        "live scope recorded outside its own? (clear exit 0, else 1)")
    s.add_argument("--excluded", action="append", default=[],
                   help="an excluded glob (the planner workspace's excluded_globs) "
                        "in addition to the epic planner's; repeatable")
    s.add_argument("--by", default=os.environ.get("CLAUNCH_SESSION", ""))
    s = verb("request", _cmd_request,
             "a user's addition request (milestone-request-v2): open it once per "
             "key, record the in/out answer (in: a direct scope with no gds6 "
             "frame), expire an unanswered one, end it")
    s.add_argument("op", choices=["open", "list", "confirm", "poll", "end"])
    s.add_argument("--key", default="",
                   help="the request's key (open: default from the text, "
                        "milestone.request_key)")
    s.add_argument("--text", default="", help="open: the request as the user wrote it")
    s.add_argument("--thread", default="", help="open: the thread the request came from")
    s.add_argument("--by", default="", help="open: who asked")
    s.add_argument("--verdict", default="", help="confirm: in or out")
    s.add_argument("--paths", nargs="+",
                   help="confirm in: the files and directories the request will touch "
                        "-- the direct scope's allowlist (space or comma separated)")
    s.add_argument("--title", default="", help="confirm in: the scope's title "
                                               "(default: the request's first line)")
    s.add_argument("--frame", default="",
                   help="confirm in: a gds6 frame whose imported scope "
                        "(external ref spec:<name>:<frame>) stands for the request "
                        "already -- used instead of a new scope")
    s.add_argument("--how", default="", choices=["", "cancelled", "withdrawn"],
                   help="end: cancelled (the user said no) or withdrawn")
    s.add_argument("--reason", default="", help="confirm out / end: why, for the thread")
    s.add_argument("--deadline-hours", type=float,
                   default=milestone.REQUEST_DEADLINE_HOURS)
    s = verb("adopt", _cmd_adopt,
             "record the user's approval to adopt commits made before the assignment")
    s.add_argument("scope")
    s.add_argument("--commits", nargs="+", required=True,
                   help="the approved commit SHAs (space or comma separated)")
    s.add_argument("--by", required=True, help="the person who approved")
    s = verb("confirm", _cmd_confirm,
             "request the human check once every scope is closed")
    s.add_argument("--head", default="", help="the integration HEAD to confirm")
    s = verb("planner", _cmd_planner,
             "show the epic's work values, or change them with --set (a board "
             "comment records the change); the only way to use another candidate test")
    s.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                   help=f"one of {', '.join(milestone.PLANNER_EDITABLE)}; repeatable")
    s.add_argument("--add", action="append", default=[], metavar="KEY=GLOB[,GLOB...]",
                   help=f"append globs to {' or '.join(milestone.PLANNER_LISTS)} "
                        "(kept, not replaced); repeatable")
    s.add_argument("--why", default="", help="the grounds, written on the comment")
    s.add_argument("--discretion", action="store_true",
                   help="a change the scheduler made on its own rule (needs --why)")
    s.add_argument("--by", default=os.environ.get("CLAUNCH_SESSION", ""),
                   help="who changed it (default: this session)")
    s = verb("worktree", _cmd_worktree,
             "create (or reuse) the scheduler's worktree of the integration branch")
    s.add_argument("--dir", required=True)
    s = verb("build", _cmd_build,
             "the engine build of the integration HEAD: the epic's build_command "
             "(a build server call); not run when the epic records none")
    s.add_argument("--worktree", required=True,
                   help="the scheduler's worktree of the integration branch")
    s.add_argument("--timeout", type=int, default=4 * 3600)
    s = verb("land", _cmd_land,
             "after the play check is closed: bring the integration branch to "
             "master by the batch's landing mode (local: --no-ff merge, no push; "
             "pr: push and open a PR, then detect its merge on later calls)")
    s.add_argument("--worktree", required=True,
                   help="the scheduler's worktree of the integration branch")
    s.add_argument("--new-pr", action="store_true",
                   help="open a fresh PR after the last one was closed without merging")
    s = verb("freeze", _cmd_freeze,
             "after MILESTONE ON MASTER: ask the planner for its one-time freeze "
             "of the milestone's results")
    s.add_argument("--by", default=os.environ.get("CLAUNCH_SESSION", ""))
    s = verb("base", _cmd_base,
             "the base master the batch's landing mode reads (local master, or "
             "the remote's after a fetch)")
    s.add_argument("--no-fetch", action="store_true")
    s = verb("gds6", _cmd_gds6,
             "the scope workflow's planner calls over HTTP (planner contract v2): "
             "scan, design, wait, status, packet, retry, "
             "reject (send the run's open design round back with --feedback; a preview unless "
             "--apply --round <n> --ref <where>; --keep also pins the reason on the frame; "
             "JSON out; exit 10 the round moved since the preview), export (the milestone's spec yaml; "
             "gds6 reopens ended scopes of the milestone and records the export), "
             "pred-override (flip or remove a frame's predecessor: a dry run unless --apply; "
             "revert --action <id> undoes one; exit 4 gds6 refused a predecessor cycle), "
            "ui-drafts (read only: the UI design request drafts that block a scope, as one JSON line); "
             "resources (read only: the resource needs nothing secures yet, per scope; --json prints "
             "gds6's answer as it is; it never re-reads the catalog; with --ensure it asks gds6 to "
             "measure when its catalog is not current, trigger scheduler, and with --wait <s> waits "
             "for it and prints the measurement time, ref@sha and the unsecured count before -> after; "
             "without --wait the result is unconfirmed and no after value is printed; there is no "
             "forced measurement, that is a person's button in gds6); "
             "exit 0 ok, 1 refused, 2 unreachable, "
             "3 decision wait, 4 outside the milestone, 5 wait timed out, 6 open old run, "
             "7 retry needed (design, status, or wait: the run's last turn failed; the first line "
             "is the retry command), "
             "8 export refused with 409 (gds6's error is printed), "
             "9 export refused by the permissions table (an agent; no request is sent), "
             "10 decision answer or new refused with 409 (gds6's current state is printed; "
             "nothing is written), 11 design held by a prerequisite mismatch (nothing sent), "
             "12 gds6 answered 5xx (resources --ensure), 64 usage "
             "(resources --ensure: a measurement that ended with a last_error whose time, or "
             "the run's started_at, cannot be read as a timestamp is exit 0, result unconfirmed "
             "-- like --wait 0 -- with the error printed); "
             "decision answer --decision <id> --option <number> --revision <n> --ref <where>: "
             "answers a gds6 card; decision new --question <q> --option label=proposal (2 to 4) "
             "--rule <lineage id> --ref <where>: opens a card the scheduler raised")
    s.add_argument("op", choices=("scan", "design", "wait", "status", "packet", "retry", "export",
                                  "pred-override", "decision", "reject", "ui-drafts", "resources"))
    # No choices= here: argparse (3.14) checks an omitted positional's string
    # default against choices too, so '' failed every other op with exit 2
    # (claunch-ypusp). The value is checked in _cmd_gds6 / _cmd_pred_override.
    s.add_argument("sub", nargs="?", default="",
                   help="pred-override: revert (undo a recorded flip or remove by --action); "
                        "decision: answer or new")
    s.add_argument("--decision", default="",
                   help="decision answer: the gds6 decision id")
    s.add_argument("--option", action="append", default=[],
                   help="decision answer: the option's number as the gds6 card shows it "
                        "(1 is the first; the CLI sends gds6's ordinal, number minus 1), "
                        "once; decision new: label=proposal (repeat, 2 to 4)")
    s.add_argument("--revision", type=int, default=None,
                   help="decision answer: the card revision the answer was read at")
    s.add_argument("--ref", default="",
                   help="reject --apply: where the reject was decided; the same --ref on the same "
                        "run is applied once. decision answer, new: where the answer or question came from "
                        "(a thread or message id); it feeds the request id")
    s.add_argument("--session", default="",
                   help="decision answer, new: the scheduler session the call is made for, "
                        "printed with the command. A person runs it from a shell with no "
                        "session, so it names one here; default CLAUNCH_SESSION. The permission "
                        "gate still reads the caller from the shell, not from this flag")
    s.add_argument("--question", default="", help="decision new: the planning question")
    s.add_argument("--rule", action="append", default=[],
                   help="decision new: a rule lineage id the question is about (repeat)")
    s.add_argument("--pred", default="",
                   help="pred-override: the predecessor scope (or frame id)")
    s.add_argument("--mode", default="", choices=("flip", "remove"),
                   help="pred-override: flip the order with --pred, or remove --pred")
    s.add_argument("--action", default="",
                   help="pred-override revert: the action id to undo")
    s.add_argument("--reason", default="",
                   help="pred-override: why (1..500 characters, required)")
    s.add_argument("--request-id", default="",
                   help="pred-override: an idempotence key; the same id answers the first call")
    s.add_argument("--apply", action="store_true",
                   help="pred-override, reject: write (the default is a dry run that writes nothing)")
    s.add_argument("--feedback", default="",
                   help="reject: the reason, 1 to 2000 characters; the next round reads it")
    s.add_argument("--keep", action="store_true",
                   help="reject: also keep the reason as a pin on the frame (default off)")
    s.add_argument("--round", type=int, default=None,
                   help="reject: the round the preview named; --apply needs it and sends nothing "
                        "when the run is on another round")
    s.add_argument("--milestone", default="",
                   help="export: the milestone id (default: the epic's planner milestone)")
    s.add_argument("--out", default="",
                   help="export: write the yaml to this file (default: print it)")
    s.add_argument("--server", default="",
                   help="export: the server URL gds6 names in the export (query server=, "
                        "no credentials)")
    s.add_argument("--frames", default="",
                   help="export: comma-separated frame ids to include (query frames=)")
    s.add_argument("--drop-unincluded", action="store_true",
                   help="export: drop the frames not included (query drop_unincluded=1)")
    s.add_argument("--frame", default="", help="design: the scope's frame id")
    s.add_argument("--branch", default="", help="scan, design: the work branch")
    s.add_argument("--root", default="",
                   help="scan, design (contract v2): the work directory on gds6's machine")
    s.add_argument("--remote", default="",
                   help="scan, design (contract v3): the remote name the work branch was "
                        "pushed to (a remote of gds6's clone, e.g. origin); with --sha")
    s.add_argument("--sha", default="",
                   help="scan, design (contract v3): the full SHA pushed at --branch "
                        "(the branch's exact tip); with --remote, never with --root")
    s.add_argument("--stage", default="wiring", choices=("wiring", "design"))
    s.add_argument("--run", default="", help="wait, status, packet, retry, reject: the design run id")
    s.add_argument("--timeout", type=float, default=1800,
                   help="wait: seconds before exit 5")
    s.add_argument("--poll", type=float, default=5.0,
                   help="wait, resources --ensure --wait: seconds between reads")
    s.add_argument("--ensure", action="store_true",
                   help="resources: ask gds6 to measure the catalog when it is not current "
                        "(POST /api/catalog/ensure, trigger scheduler); fresh does nothing")
    s.add_argument("--wait", type=float, default=0.0, dest="ensure_wait",
                   help="resources --ensure: seconds to wait for the measurement to end "
                        "(default 0: start it and report it unconfirmed); exit 5 when it "
                        "is still measuring")
    s = verb("reconcile", _cmd_reconcile,
             "make the board follow gds6's milestone placement (claunch-zgrbz): a "
             "scope gds6 placed in another milestone or out is unassigned, labelled "
             "moved and closed (not counted as done), one placed back opens again, "
             "and the new milestone's issue is linked supersedes. Covers moves made "
             "outside unlock (milestone-recalc apply, a person's PUT). exit 0 done, "
             "1 a board write failed, 2 gds6 unreachable, 64 usage")
    s.add_argument("--dry-run", action="store_true",
                   help="read and answer what would change; nothing is written")
    s = verb("dep", _cmd_dep,
             "record that a scope waits on other issues, on the board and in gds6 "
             "(claunch-1spa0): the blockers with a planner frame go to gds6's move-after "
             "(dry run first) so the design's planned_scope has them. exit 0 recorded, "
             "1 refused (gds6's 400 unknown_prereq/order/cycle: nothing written anywhere), "
             "2 unreachable (nothing written), 3 the board took them and gds6 waits on an "
             "open run (PREREQ GDS6 PENDING; run it again once the run is closed), 64 usage. "
             "`dep sync` (claunch-6dyse): every framed open scope's board prerequisites "
             "against gds6's; judges only (gds6 dry runs, nothing written) unless --apply. "
             "Only board->gds6 is recorded; gds6-only prerequisites are reported. exit 0 no "
             "difference / all recorded, 2 gds6 unreachable, 13 differences found (nothing "
             "written), 14 some scope could not be compared, 15 --expect digest differs "
             "(nothing written), 16 some recorded and some skipped, 17 none recorded, 64 usage")
    s.add_argument("op", choices=("add", "sync"))
    s.add_argument("scope", nargs="?", default="", help="add: the scope that waits")
    s.add_argument("blockers", nargs="*", help="add: the issues it waits on")
    s.add_argument("--scope", dest="only", action="append", default=[],
                   help="sync: judge only this scope (repeat for more)")
    s.add_argument("--apply", action="store_true",
                   help="sync: record the judgement's list (needs --reason and --expect). "
                        "Run it only once gds6-0qw1.73 (move-after moves back only) has "
                        "landed; until then a scope gds6 would pull forward is skipped")
    s.add_argument("--expect", default="",
                   help="sync --apply: the digest the judgement printed; another judgement "
                        "now writes nothing")
    s.add_argument("--reason", default="",
                   help="why the scope waits on them (required, 1..500 characters; the "
                        "audit comment and gds6's action record carry it)")
    s.add_argument("--request-id", default="",
                   help="idempotency key: the same value answers gds6's first answer")
    s = verb("unlock", _cmd_unlock,
             "resolve a locked scope through gds6's scheduler actions (claunch-6m94o): "
             "abandon (close its given-up design run), move-after, defer, revert, and "
             "the reads actions, candidates. A write is dry-run first and sent only "
             "inside the scheduler's discretion or with --approved-by; exit 0 done, "
             "1 refused, 2 unreachable, 3 the user decides (nothing written), 64 usage. "
             "Nothing here answers a decision. stop <scope|frame> --reason --thread: "
             "gds6 judges whether the run may be stopped and a card goes to the thread; "
             "only the person's press on it stops the run (claunch-px83d). "
             "stop --apply: the calling agent session stops the run itself and "
             "reports it (claunch-5snza)")
    s.add_argument("op", choices=("abandon", "move-after", "defer", "revert", "actions",
                                  "candidates", "stop"))
    s.add_argument("scope", nargs="?", default="",
                   help="the scope id (revert: the action id; actions: optional)")
    s.add_argument("--reason", default="", help="writes: why (1..500 characters)")
    s.add_argument("--after", nargs="+", default=[],
                   help="move-after: the scopes (or frame ids) it goes after")
    s.add_argument("--milestone", default="",
                   help="move-after: also move it to this milestone (a milestone change: "
                        "the scheduler's while MILESTONE_CHANGE_ON_DISCRETION)")
    s.add_argument("--run", default="",
                   help="abandon: the design run (default: the scope's DESIGN run); "
                        "actions: filter by run")
    s.add_argument("--approved-by", default="",
                   help="who approved a call outside the discretion (a hold card's answer)")
    s.add_argument("--request-id", default="",
                   help="idempotency key: the same value answers gds6's first answer")
    s.add_argument("--dry-run", action="store_true",
                   help="dry run and judge only; nothing is written")
    s.add_argument("--limit", type=int, default=0, help="actions: how many")
    s.add_argument("--before", default="", help="actions: the cursor (next) to page from")
    s.add_argument("--thread", default="",
                   help="stop: the thread (th-...) the person's stop card is posted to; "
                        "with --apply, where the agent's stop is reported")
    s.add_argument("--apply", action="store_true",
                   help="stop: stop the run now as this agent session (caller_kind agent, "
                        "gds6-0qw1.78; refused outside a claunch session) -- no card: the "
                        "stop is reported in --thread, STOPPED goes on the scope issue and "
                        "the waiting sessions are told (claunch-5snza)")
    s.add_argument("--notify", nargs="+", default=[],
                   help="stop --apply: more sessions to tell (beside the scope issue's "
                        "assignee and the sessions JOINED to it)")
