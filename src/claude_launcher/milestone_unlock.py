"""``claunch milestone unlock ...`` -- resolving a locked scope (claunch-6m94o).

A scope locks when its design is given up because a state it builds on is not
in the code yet (shelter-zero-2-2ne: gds6 recorded the give-up as
``blocker_kind = "missing_prerequisite"``). gds6-0qw1.13 lets the scheduler
close that design run and move the scope after the scopes it needs, or out of
the milestone (:mod:`planner_scheduler`). This module is claunch's side of
it: when the scheduler may call those on its own, how often, and what the
board records.

The policy is code, not workflow prose: every write is first sent as a dry
run, :func:`judge` reads that answer, and only an allowed call is sent for
real. A call outside the discretion raises :class:`NeedsUser` with nothing
written -- the scheduler then holds the scope, asks the user with a hold card
and calls again with ``approved_by``.

Discretion (no question to the user) needs all of:

* the scope is not held and not waiting on a decision (a question is open);
* ``abandon``: the dry run's ``before.give_up.blocker_kind`` is
  :data:`ABANDON_BLOCKER` (s6451 th-cfea91 m-28036dbd);
* ``move-after``: at most :data:`AFTER_MAX` ``after`` frames, each among the
  first :data:`CANDIDATES_TOP` of gds6's prereq candidates; a move that changes
  the milestone -- a ``milestone`` named, or an answer that says so -- only
  while :data:`MILESTONE_CHANGE_ON_DISCRETION` (the user's 1-a, claunch-1t24e);
* ``defer`` only when :data:`DEFER_ON_DISCRETION`;
* the scope has had no discretionary action of that kind before
  (:data:`PER_SCOPE`, reverted ones counted -- no back and forth) and at most
  :data:`PER_MILESTONE` scopes of the milestone have had one.

The order is gds6's: close the abandoned run first, then move or defer (a
move or defer with a run open answers ``409 open_runs``).

A move that changes the milestone closes the scope on the board as
``moved`` -- unassigned first, since ``bd close`` refuses an actor that is
not the assignee (claunch-zgrbz, the exit 1 of shelter-zero-2-2ne) -- and
records the new milestone's key; :func:`reconcile` does the same for the
moves gds6 makes without an unlock (``milestone-recalc apply``, a person's
placement).

Nothing here answers a person's question: gds6 refuses ``close-abandoned``
on a run waiting on one (``409 waiting_human``), and so does :func:`judge`
on a scope with the decision-wait label.
"""
from __future__ import annotations

import json
import re
from typing import Dict, List, Optional
from urllib.parse import quote

from . import milestone, planner_http, planner_scheduler
from .milestone import MilestoneError

#: The board comment of one recorded gds6 scheduler action.
ACTION = "SCHEDULER ACTION"
#: The board comment of a reverted one.
REVERTED = "SCHEDULER ACTION REVERTED"
#: The epic's comment when a scope leaves (or comes back to) the milestone.
SCOPE_LEFT = "SCOPE LEFT MILESTONE"
SCOPE_BACK = "SCOPE BACK IN MILESTONE"
#: The scope's own comment when it moved to another milestone or out
#: (claunch-zgrbz): the new key and the worker it was taken from.
MOVED = "SCOPE MOVED"
#: The board actions of gds6-0qw1.25's ``board`` block.
SUPERSEDE, RETIRE, RESTORE, NONE = "supersede", "retire", "restore", "none"
#: ``approved by`` of an action the scheduler took on its own.
DISCRETION = "discretion"

#: The give-up kind the scheduler may close a design run for on its own.
ABANDON_BLOCKER = "missing_prerequisite"
#: User decision th-cfea91 m-6fea052e (1-a, 2-a; asked in m-aa15dc48): a
#: move that changes the milestone is the scheduler's to make (and to report
#: to the user's thread afterwards -- revertible with ``unlock revert``); a
#: defer stays the user's.
DEFER_ON_DISCRETION = False
MILESTONE_CHANGE_ON_DISCRETION = True
#: A discretionary move-after goes after at most this many scopes, each one
#: of the first this-many prereq candidates in gds6's order (most shared
#: anchors first). Which ones -- the give-up's needed_action against the
#: titles -- is the scheduler's choice; the command enforces only these two
#: (s1433 th-cfea91 m-30bb1114: 2ne had 117 candidates, and going after all
#: of them puts it at the end).
CANDIDATES_TOP = 10
AFTER_MAX = 3
#: Discretionary actions of one kind (close-abandoned; move-after|defer) per scope.
PER_SCOPE = 1
#: Scopes of one milestone that may have a discretionary action.
PER_MILESTONE = 5

OPS = {"abandon": "close-abandoned", "move-after": "move-after", "defer": "defer"}


def kind_of(kind) -> str:
    """One spelling for an action kind: gds6 answers ``close_abandoned`` and
    the paths say ``close-abandoned`` (claunch-li9qp F1, live 2026-12-09), so
    every comparison, and the audit comment, reads the hyphen form."""
    return str(kind or "").strip().lower().replace("_", "-")
#: The kinds gds6 can revert.
REVERTIBLE = ("defer", "move-after", "external-pred")

EXIT = {"ok": 0, "refused": 1, "unreachable": 2, "ask": 3, "usage": 64}

_ACTION_LINE = re.compile(rf"^{ACTION} (\S+) (\S+)")
_REVERTED_LINE = re.compile(rf"^{REVERTED} (\S+)")


class NeedsUser(Exception):
    """The call is outside the scheduler's discretion; nothing was written.
    ``dry`` is gds6's dry-run answer (``None`` when the refusal came first)."""

    def __init__(self, why: str, dry: Optional[dict] = None):
        super().__init__(why)
        self.dry = dry


# --------------------------------------------------------------------------- #
# reading the board
# --------------------------------------------------------------------------- #

def _ids(row: dict) -> List[str]:
    """The issues ``row`` waits on, from whichever shape the board answered."""
    out = [str(x) for x in row.get("blocked_by") or []]
    for d in row.get("dependencies") or []:
        if isinstance(d, dict) and d.get("dependency_type", "blocks") == "blocks":
            out.append(str(d.get("id") or d.get("depends_on_id") or ""))
    return [x for x in out if x]


def waits_on(board, scope: str) -> set:
    """The issues ``scope`` already waits on (blocks), read with ``show``: a
    ``list`` row -- what :func:`target`'s ``row`` is -- carries no edges on
    bd 1.3.4 (claunch-apctp), so reading it there finds none and a
    dependency already on the board is written again (claunch-1spa0)."""
    return set(_ids(board.show(scope)))


def target(board, name: str, scope: str, *, moved: bool = False) -> dict:
    """``{row, frame, epic, check, frames}``: the scope, its planner frame,
    the epic, the human check's id and every framed scope's ``{frame: id}``
    (moved-away scopes included, so a revert finds its frame). ``moved``
    also answers a scope that moved away."""
    row = milestone._scope(board, name, scope, moved=moved)
    epic = milestone.find_epic(board, name)
    kids = milestone.children(board, name, epic["id"])
    checks = [r for r in kids if milestone.is_check(r)]
    frames = {milestone._frame_of(r, name): r["id"] for r in kids
              if (milestone.is_scope(r) or milestone.is_moved(r))
              and milestone._frame_of(r, name)}
    return {"row": row, "frame": milestone._frame_of(row, name), "epic": epic["id"],
            "check": checks[0]["id"] if checks else "", "frames": frames,
            "kids": {str(r["id"]) for r in kids}}


_RUN_ID = re.compile(r"\b(run\.[0-9a-f]{6,})\b")


def design_run(board, scope: str, *, conn: Optional[dict] = None, row: Optional[dict] = None,
               opener=None) -> dict:
    """The scope's design run: ``{run, source}``, first match wins.

    1. ``design``: its last ``DESIGN <run> @ ...`` comment (the scope workflow
       writes it once the design is done).
    2. ``gds6``: the newest run of its frame on gds6 that is this scope's
       (:func:`planner_http._owned`: its scope worktree or ``scope/<id>``
       branch). A design that failed leaves no DESIGN comment -- and that is
       the run abandon closes (claunch-li9qp F3: shelter-zero-2-2ne).
    3. ``failed``: the run id in its last ``SCOPE FAILED`` comment (the
       worker's ``milestone fail`` report), when gds6 could not be asked.
    ``{run: "", source: ""}`` when none answers."""
    texts = milestone._comments(board, scope)
    run = ""
    for t in texts:
        m = milestone._DESIGN_LINE.match(t)
        if m and m.group(1) != "direct":
            run = m.group(1)
    if run:
        return {"run": run, "source": "design"}
    frame = str((row or {}).get("frame") or "")
    if conn and frame:
        kw = {"opener": opener} if opener is not None else {}
        try:
            listed = planner_http.get(conn["server"], conn["workspace"], "/api/delivery",
                                      {"frame_id": frame}, session=conn.get("session") or "",
                                      **kw)
        except (planner_http.Unreachable, planner_http.Refused, ValueError):
            listed = {}
        own = {"id": scope, "branch": str((row or {}).get("branch") or "")}
        mine = [r for r in listed.get("runs") or []
                if isinstance(r, dict) and r.get("run_id") and planner_http._owned(r, own)]
        mine.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
        if mine:
            return {"run": str(mine[0]["run_id"]), "source": "gds6"}
    for t in reversed(texts):
        if t.startswith(milestone.SCOPE_FAILED):
            m = _RUN_ID.search(t)
            if m:
                return {"run": m.group(1), "source": "failed"}
    return {"run": "", "source": ""}


def records(texts: List[str]) -> List[dict]:
    """The recorded actions in a scope's comments, oldest first:
    ``{kind, action_id, approved_by, board, reverted}``."""
    out: List[dict] = []
    reverted = set()
    for t in texts:
        m = _REVERTED_LINE.match(t)
        if m:
            reverted.add(m.group(1))
            continue
        m = _ACTION_LINE.match(t)
        if m:
            f = milestone._fields(t)
            out.append({"kind": kind_of(m.group(1)), "action_id": m.group(2),
                        "approved_by": f.get("approved by", ""),
                        "board": [x for x in f.get("board", "").split("; ") if x and x != "-"]})
    for r in out:
        r["reverted"] = r["action_id"] in reverted
    return out


def _discretionary(rec: dict) -> bool:
    return rec["approved_by"] == DISCRETION


def _scopes_used(board, name: str, frames: Dict[str, str]) -> List[str]:
    """Scopes of the milestone with a discretionary action on record."""
    ids = [sid for sid in frames.values()]
    milestone._prefetch(board, ids)   # one bulk show (CliBoard.show_many), not one per scope
    return [sid for sid in ids
            if any(_discretionary(r) for r in records(milestone._comments(board, sid)))]


# --------------------------------------------------------------------------- #
# the policy
# --------------------------------------------------------------------------- #

def milestone_changed(answer: dict) -> bool:
    """Whether a defer or move-after answer takes the scope out of its
    milestone: gds6's ``milestone_changed``, or a ``before``/``after`` pair
    whose milestone or membership differ."""
    if answer.get("milestone_changed"):
        return True
    b, a = answer.get("before"), answer.get("after")
    if not isinstance(b, dict) or not isinstance(a, dict):
        return False
    if a.get("in_milestone") is False:
        return True
    return "milestone" in a and a.get("milestone") != b.get("milestone")


def judge(op: str, *, row: dict, dry: dict, after: List[str], milestone_arg: str,
          candidates: Optional[List[dict]], history: List[dict], scopes_used,
          scope: str) -> str:
    """``""`` when the scheduler may make this call on its own, else why it
    may not (a person decides)."""
    labels = milestone._labels(row)
    if milestone.LABEL_HOLD in labels:
        return "the scope is held: a question to the user about it is open"
    if milestone.LABEL_DECISION in labels:
        return "the scope waits on a decision: the answer is a person's"
    kind = OPS[op]
    if op == "abandon":
        before = dry.get("before") if isinstance(dry.get("before"), dict) else {}
        give_up = before.get("give_up") if isinstance(before.get("give_up"), dict) else {}
        blocker = str(give_up.get("blocker_kind") or "")
        if blocker != ABANDON_BLOCKER:
            return (f"the design was given up for {blocker or 'no recorded reason'}, "
                    f"not {ABANDON_BLOCKER}")
    elif op == "defer":
        if not DEFER_ON_DISCRETION:
            return "a defer takes the scope out of the milestone: the user decides"
    else:
        # Naming a milestone is a milestone change: the same constant decides
        # (claunch-1t24e). gds6 refuses a move after scopes of a later
        # milestone without one (400 order), so with 1-a this is the call.
        if milestone_arg and not MILESTONE_CHANGE_ON_DISCRETION:
            return "moving the scope to another milestone: the user decides"
        if len(after) > AFTER_MAX:
            return (f"{len(after)} scopes to go after (limit {AFTER_MAX}): "
                    "the user decides")
        top = [str(c.get("frame_id") or "") for c in (candidates or [])[:CANDIDATES_TOP]]
        stray = [f for f in after if f not in top]
        if stray:
            return (f"not among the top {CANDIDATES_TOP} prereq candidates of this scope: "
                    f"{', '.join(stray)}")
    if op != "abandon" and milestone_changed(dry) and not MILESTONE_CHANGE_ON_DISCRETION:
        return "the answer changes the milestone (milestone_changed): the user decides"
    same = [r for r in history if _discretionary(r)
            and (r["kind"] == kind if kind == "close-abandoned"
                 else r["kind"] in ("move-after", "defer"))]
    if len(same) >= PER_SCOPE:
        return (f"the scope already had {len(same)} discretionary {kind} action(s) "
                f"(limit {PER_SCOPE}): the user decides")
    # The milestone-wide count reads other scopes' comments: asked last, only
    # for a call every other rule allows (claunch-li9qp F2). A callable is
    # called here; a list is taken as it is.
    if callable(scopes_used):
        scopes_used = scopes_used()
    if scope not in scopes_used and len(scopes_used) >= PER_MILESTONE:
        return (f"{len(scopes_used)} scopes of this milestone already had a discretionary "
                f"action (limit {PER_MILESTONE}): the user decides")
    return ""


# --------------------------------------------------------------------------- #
# acting
# --------------------------------------------------------------------------- #

def _line(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True) if value is not None else "-"


def audit_text(answer: dict, *, reason: str, caller: str, approved_by: str,
               effects: List[str]) -> str:
    target_line = (f"run {answer['run_id']}" if answer.get("run_id")
                   else f"frame {answer.get('frame_id') or '-'}")
    return "\n".join([
        f"{ACTION} {kind_of(answer.get('kind'))} {answer.get('action_id')} — {reason}",
        f"- caller: {caller}",
        f"- target: {target_line}",
        f"- before: {_line(answer.get('before'))}",
        f"- after: {_line(answer.get('after'))}",
        f"- request: {answer.get('request_id') or '-'}",
        f"- revertible: {'yes' if answer.get('revertible') else 'no'}",
        f"- approved by: {approved_by or DISCRETION}",
        f"- board: {'; '.join(effects) or '-'}",
    ])


def _dest(answer: dict) -> str:
    a = answer.get("after") if isinstance(answer.get("after"), dict) else {}
    if a.get("in_milestone") is False:
        return "OUT"
    return str(a.get("milestone") or "OUT")


def _frames(tgt: dict, after: List[str]) -> List[str]:
    """``after`` as frames: a scope id of this milestone is its frame."""
    return [next((f for f, i in tgt["frames"].items() if i == x), x) for x in after]


def act(board, name: str, op: str, scope: str, *, reason: str, conn: dict,
        after: Optional[List[str]] = None, milestone_arg: str = "", run: str = "",
        approved_by: str = "", request_id: str = "", dry_only: bool = False,
        caller: str = "", client=planner_scheduler, opener=None, notify=None) -> dict:
    """One defer / move-after / abandon on ``scope``: dry run, :func:`judge`
    (skipped when ``approved_by`` names who approved), the real call, the
    board's audit comment and its board effects. Raises :class:`NeedsUser`
    when the call is outside the discretion, with nothing written."""
    board = milestone._snapshot(board)
    if op not in OPS:
        raise MilestoneError(f"unlock: unknown op {op!r} ({', '.join(OPS)})")
    reason = planner_scheduler.check_reason(reason)
    caller = caller or planner_scheduler.caller_name(conn.get("session") or "")
    tgt = target(board, name, scope)
    row = tgt["row"]
    if row.get("status") == "closed":
        raise MilestoneError(f"{scope}: closed")
    kw = {"caller": caller, "reason": reason}
    if opener is not None:
        kw["opener"] = opener
    after_frames: List[str] = []
    if op == "abandon":
        if not run:
            found = design_run(board, scope, conn=conn, opener=opener,
                               row={"frame": tgt["frame"], "branch": ""})
            run = found["run"]
        if not run:
            raise MilestoneError(f"{scope}: no design run found (no DESIGN comment, no run "
                                 "of its frame on gds6 that is this scope's, no run in a "
                                 "SCOPE FAILED comment); pass --run")
        send = lambda **k: client.close_abandoned(conn, run, **k)  # noqa: E731
    else:
        if not tgt["frame"]:
            raise MilestoneError(f"{scope}: a direct scope has no planner frame")
        if op == "defer":
            send = lambda **k: client.defer(conn, tgt["frame"], **k)  # noqa: E731
        else:
            after_frames = _frames(tgt, list(after or []))
            if not after_frames:
                raise MilestoneError("move-after: --after is required")
            send = lambda **k: client.move_after(  # noqa: E731
                conn, tgt["frame"], after_frames, milestone=milestone_arg, **k)
    rid = request_id or planner_scheduler.new_request_id(caller)
    # The dry run gets its own id: the real call must not be answered with
    # the dry run's answer by gds6's idempotency.
    dry = send(request_id=f"{rid}:dry", dry_run=True, **kw)
    if not approved_by:
        candidates = None
        if op == "move-after":
            ckw = {"opener": opener} if opener is not None else {}
            candidates = client.prereq_candidates(conn, tgt["frame"], **ckw)
        history = records(milestone._comments(board, scope))
        why = judge(op, row=row, dry=dry, after=after_frames, milestone_arg=milestone_arg,
                    candidates=candidates, history=history,
                    scopes_used=lambda: _scopes_used(board, name, tgt["frames"]),
                    scope=scope)
        if why:
            raise NeedsUser(why, dry)
    if dry_only:
        return {"scope": scope, "op": op, "dry_run": dry, "written": False}
    real = send(request_id=rid, **kw)
    changed = op != "abandon" and milestone_changed(real)
    effects: List[str] = []
    steps: list = []
    info: dict = {}
    plan: dict = {"action": NONE}
    if changed:
        plan = plan_move(real, tgt["frame"],
                         spec_of=lambda m: milestone_specs(conn, opener=opener).get(m, ""))
        effects, steps, info = _leave(board, name, tgt, scope, plan,
                                      str(real.get("action_id") or ""))
    elif op == "move-after":
        have = waits_on(board, scope)
        for f in after_frames:
            other = tgt["frames"].get(f)
            if other and other != scope and other not in have:
                effects.append(f"dep+{other}")
                steps.append((f"dep add {scope} {other} -t blocks",
                              lambda other=other: board.dep_add(scope, other)))
    audit = audit_text(real, reason=reason, caller=caller, approved_by=approved_by,
                       effects=effects)
    steps.insert(0, (f"comments add {scope} <audit>", lambda: board.comment(scope, audit)))
    out_board = _board_out(plan, effects, info)
    _apply(steps, real, audit, out_board)
    if info.get("worker"):
        out_board["notified"] = _notify(notify, info["worker"], scope, plan,
                                        str(real.get("action_id") or ""))
    out = {"scope": scope, "op": op, "answer": real, "milestone_changed": changed,
           "board": out_board, "written": True}
    if op == "abandon":
        # The run is closed: prerequisites gds6 refused for it may go in now
        # (claunch-1spa0 C2). The abandon stands whatever this answers.
        rec = retry_pending(board, name, scope, reason=reason, conn=conn, caller=caller,
                            client=client, opener=opener)
        if rec is not None:
            out["prereqs"] = rec
    return out


#: ``approved by`` of a prerequisite ``dep add`` recorded (claunch-1spa0 C2):
#: not :data:`DISCRETION`, so it counts toward no discretion limit; the
#: audit's ``caller`` and reason say who and why.
DEP_RECORD = "dep-record"
#: Exit codes of ``claunch milestone dep add``: 3 the board took the
#: prerequisites and gds6 waits on an open run.
DEP_EXIT = {"ok": 0, "refused": 1, "unreachable": 2, "pending": 3, "usage": 64}


class DepRefused(MilestoneError):
    """gds6 refused the prerequisites (400 unknown_prereq / order / cycle, a
    move out of the milestone, an ended bundle): nothing was written,
    neither on gds6 nor on the board. ``code`` is gds6's."""

    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.code = code


#: An external prerequisite's text limit in gds6 (scheduler-actions.ts LINE_MAX).
EXTERNAL_LINE_MAX = 300


def external_kind(brow: dict, name: str, kids) -> str:
    """How ``brow``, a prerequisite with no gds6 frame, may be recorded
    (claunch-uxf8y): ``external`` -- a ``scope:direct`` scope or an issue
    outside the milestone, which gds6 takes as an external prerequisite --
    or ``frameless`` -- a planner scope of this milestone that lost its
    frame, which is no external prerequisite."""
    if milestone.LABEL_DIRECT in (brow.get("labels") or []):
        return "external"
    return "frameless" if str(brow.get("id") or "") in kids else "external"


def external_state(brow: dict) -> str:
    """The state an external prerequisite is sent with: ``merged`` once the
    board closed it, ``open`` before."""
    return "merged" if brow.get("status") == "closed" else "open"


def _open_runs(exc) -> List[str]:
    body = exc.body if isinstance(getattr(exc, "body", None), dict) else {}
    out = []
    for r in body.get("open_runs") or []:
        out.append(str(r.get("run_id") or r.get("id") or r) if isinstance(r, dict) else str(r))
    return [r for r in out if r]


def record_prereqs(board, name: str, scope: str, blockers: List[str], *, reason: str,
                   conn: dict, caller: str = "", request_id: str = "",
                   client=planner_scheduler, opener=None, guard=None) -> dict:
    """``scope`` waits on ``blockers`` on the board and, for those with a
    planner frame, in gds6 too (claunch-1spa0 C2). gds6 builds a design's
    ``planned_scope`` from its own prerequisites, so one recorded on the
    board alone leaves the design blind to it (sz-m1 ww7).

    The frames go to gds6's move-after (merged into the scope's manual
    ``after``), dry run first. gds6's refusal (400 unknown_prereq: the
    prerequisite is in no milestone; 400 order: it is in a later one; 400
    cycle), a dry run that moves the scope out of its milestone or finds its
    bundle ended raises :class:`DepRefused` with nothing written anywhere --
    which milestone a prerequisite may sit in is gds6's judgement alone. A 409
    open_runs writes the board's dependencies, records
    :data:`milestone.PREREQ_GDS6_PENDING` on the scope and answers ``gds6:
    pending`` (run it again once the run is closed; C1 holds the design
    meanwhile). Otherwise the real call, the board's dependencies and the
    audit comment (``approved by`` :data:`DEP_RECORD`, so no discretion limit
    counts it). An unreachable gds6 raises before anything is written.

    A prerequisite with no frame that :func:`external_kind` calls
    ``external`` (a ``scope:direct`` scope such as sz-m1 5tq.48, or an issue
    outside the milestone) goes to gds6 as an external prerequisite
    (claunch-uxf8y, gds6-0qw1.67) with the state the board gives it
    (:func:`external_state`); one gds6 already holds in that state is not
    written again, one in the other state is updated with ``issue`` and
    ``state`` only. Its dry run goes with the others before any write; a
    refusal (400 bad_*, 404 not_in_milestone) writes nothing. A frameless
    scope of this milestone (``frameless``) raises :class:`DepRefused`
    (``scope_without_frame``) with nothing written.

    ``guard(dry)``, when given, reads the move-after dry run's answer before
    any write and may raise :class:`DepRefused` to write nothing (``dep
    sync`` skips a scope gds6 would pull forward, claunch-6dyse); ``dep
    add`` passes none.

    Answers ``{scope, gds6: none|recorded|unchanged|pending, added, frames,
    plain, external, open_runs, answer}``; ``external`` rows are ``{issue,
    state, result: recorded|updated|unchanged, action_id?}``."""
    from .planner_http import Refused
    board = milestone._snapshot(board)
    reason = planner_scheduler.check_reason(reason)
    caller = caller or planner_scheduler.caller_name(conn.get("session") or "")
    tgt = target(board, name, scope)
    row = tgt["row"]
    if row.get("status") == "closed":
        raise MilestoneError(f"{scope}: closed")
    blockers = list(dict.fromkeys(str(b) for b in blockers if b))
    if not blockers:
        raise MilestoneError("dep add: name the issues the scope waits on")
    if scope in blockers:
        raise MilestoneError(f"{scope}: a scope does not wait on itself")
    frames: Dict[str, str] = {}
    plain: List[str] = []
    externals: Dict[str, dict] = {}
    milestone._prefetch(board, blockers)
    for b in blockers:
        brow = board.show(b)
        f = milestone._frame_of(brow, name) or milestone._any_frame(brow)
        if f and tgt["frame"]:
            frames.setdefault(f, b)
        elif not tgt["frame"]:
            plain.append(b)
        elif external_kind(brow, name, tgt.get("kids") or ()) == "external":
            externals[b] = brow
        else:
            raise DepRefused(
                f"{b} is a scope of this milestone with no gds6 frame and no "
                f"{milestone.LABEL_DIRECT} label: gds6 cannot record it — give it its gds6 "
                f"frame (import the milestone spec again), or label it {milestone.LABEL_DIRECT} "
                "if it is a scope made outside gds6; nothing written", "scope_without_frame")
    have = waits_on(board, scope)
    added = [b for b in blockers if b not in have]
    out = {"scope": scope, "gds6": "none", "added": added, "frames": sorted(frames),
           "plain": plain, "external": [], "open_runs": [], "answer": None}
    blocker_line = "- blockers: " + " ".join(frames.values())

    def board_deps() -> list:
        return [(f"dep add {scope} {b} -t blocks", lambda b=b: board.dep_add(scope, b))
                for b in added]

    def board_only(steps: list) -> None:
        # No gds6 write precedes these: a failure is the board's alone.
        for i, (label, run) in enumerate(steps):
            try:
                run()
            except MilestoneError as exc:
                raise MilestoneError(f"{exc} — not done: "
                                     + "; ".join(lbl for lbl, _ in steps[i:])) from None

    if not frames and not externals:
        board_only(board_deps())
        return out
    rid = request_id or planner_scheduler.new_request_id(caller)
    kw = {"caller": caller, "reason": reason}
    if opener is not None:
        kw["opener"] = opener
    after = sorted(frames)

    # External prerequisites (claunch-uxf8y): every dry run before any write.
    ext_plan = []
    for b, brow in externals.items():
        state = external_state(brow)
        try:
            dry_e = client.external_pred(conn, tgt["frame"], b, state, dry_run=True,
                                         request_id=f"{rid}:ext:{b}:dry",
                                         title=str(brow.get("title") or b)[:EXTERNAL_LINE_MAX],
                                         provides=reason[:EXTERNAL_LINE_MAX], **kw)
        except Refused as exc:
            code = planner_scheduler.code_of(exc)
            raise DepRefused(f"gds6 refused the external prerequisite {b} ({exc.status} "
                             f"{code or '-'}): {exc} — nothing written (board nor gds6)",
                             code) from None
        prev = dry_e.get("previous") if isinstance(dry_e.get("previous"), dict) else None
        ext_plan.append((b, brow, state, prev))

    def ext_writes() -> List[str]:
        effects = []
        for b, brow, state, prev in ext_plan:
            if prev and prev.get("state") == state:
                out["external"].append({"issue": b, "state": state, "result": "unchanged"})
                continue
            first = {} if prev else {
                "title": str(brow.get("title") or b)[:EXTERNAL_LINE_MAX],
                "provides": reason[:EXTERNAL_LINE_MAX]}
            ans = client.external_pred(conn, tgt["frame"], b, state,
                                       request_id=f"{rid}:ext:{b}", **first, **kw)
            result = "updated" if prev else "recorded"
            out["external"].append({"issue": b, "state": state, "result": result,
                                    "action_id": ans.get("action_id")})
            effects.append(f"external:{b}={state}")
            # dep+ only when this call added the board's dependency: revert
            # takes back what the audit says the call added, never a
            # dependency that was there before (claunch-uxf8y review A, A2).
            effects = ([f"dep+{b}"] if b in added else []) + [f"external:{b}={state}"]
            audit = audit_text(ans, reason=reason, caller=caller, approved_by=DEP_RECORD,
                               effects=effects)
            _apply([(f"comments add {scope} <external audit>",
                     lambda audit=audit: board.comment(scope, audit))], ans, audit)
        return effects

    if not frames:
        ext_writes()
        board_only(board_deps())
        out["gds6"] = "recorded" if any(e["result"] != "unchanged"
                                        for e in out["external"]) else "unchanged"
        return out

    def send(**k):
        return client.move_after(conn, tgt["frame"], after, **k, **kw)

    def pending(exc) -> dict:
        runs = _open_runs(exc)
        text = "\n".join([
            f"{milestone.PREREQ_GDS6_PENDING}: {scope} — 보드에는 선행 의존을 기록했고 gds6 는 "
            f"열린 전달 실행({', '.join(runs) or '-'}) 때문에 거절했다(409 open_runs). 그 "
            "사이 설계는 선행 대조(PREREQ MISMATCH)에서 막힌다. 실행이 닫히면 다시: "
            f"`claunch milestone dep add {scope} {' '.join(frames.values())} --spec {name} "
            "--reason ...`",
            f"- caller: {caller}",
            f"- reason: {reason}",
            f"- frames: {' '.join(after)}",
            blocker_line,
        ])
        ext_writes()
        board_only(board_deps() + [(f"comments add {scope} <pending>",
                                    lambda: board.comment(scope, text))])
        out.update(gds6="pending", open_runs=runs)
        return out

    try:
        dry = send(request_id=f"{rid}:dry", dry_run=True)
    except Refused as exc:
        code = planner_scheduler.code_of(exc)
        if exc.status == 409 and code == "open_runs":
            return pending(exc)
        raise DepRefused(f"gds6 refused the prerequisites ({exc.status} {code or '-'}): "
                         f"{exc} — nothing written (board nor gds6)", code) from None
    if milestone_changed(dry):
        raise DepRefused("gds6's dry run moves the scope to another milestone — dep add "
                         "only records prerequisites; nothing written", "milestone_changed")
    if dry.get("source_ended"):
        raise DepRefused(f"the scope's bundle has ended ({_line(dry.get('source_ended'))}) — "
                         "nothing written", "ended")
    if guard is not None:
        guard(dry)
    try:
        real = send(request_id=rid)
    except Refused as exc:
        if exc.status == 409 and planner_scheduler.code_of(exc) == "open_runs":
            return pending(exc)   # a run opened between the dry run and the call
        raise
    ext_writes()
    effects = [f"dep+{b}" for b in added]
    audit = audit_text(real, reason=reason, caller=caller, approved_by=DEP_RECORD,
                       effects=effects)
    steps = [(f"comments add {scope} <audit>", lambda: board.comment(scope, audit))]
    steps += board_deps()
    waited = milestone.pending_prereqs(milestone._comments(board, scope))
    if waited:
        done = "\n".join([f"{milestone.PREREQ_GDS6_RECORDED}: {scope} — gds6 가 선행을 받았다"
                          f"({real.get('action_id') or '-'}).", blocker_line])
        steps.append((f"comments add {scope} <recorded>", lambda: board.comment(scope, done)))
    _apply(steps, real, audit, {"action": NONE, "effects": effects})
    out.update(gds6="recorded", answer=real)
    return out


def sync_external_states(board, name: str, frame: str, *, conn: dict, caller: str = "",
                         client=planner_scheduler, opener=None) -> List[dict]:
    """Before a design (claunch-uxf8y): bring the state of each external
    prerequisite gds6 holds for ``frame``'s scope to the board's. gds6 reads
    that state into the design input only (gds6 delivery-service.ts), so
    this is the moment it is used, whichever road closed the prerequisite.

    For every board prerequisite of the scope that :func:`external_kind`
    calls ``external``: a dry run reads the one gds6 holds (``previous``);
    the same state is ``unchanged``, another is updated with ``issue`` and
    ``state`` (``updated``, an audit comment on the scope), none is
    ``not_recorded`` (``dep add`` records it; nothing written here). A
    failure of one is ``failed`` with its ``error``; the others go on.
    Answers ``[{issue, state, result, error?, action_id?}]`` -- the caller
    warns and the design goes on whatever it holds."""
    from .planner_http import Refused, Unreachable
    caller = caller or planner_scheduler.caller_name()
    sid = next((r["id"] for r in milestone.children(board, name,
                                                     milestone.find_epic(board, name)["id"])
                if milestone._frame_of(r, name) == frame), "")
    if not sid:
        return []
    kids = {str(r["id"]) for r in milestone.children(board, name,
                                                      milestone.find_epic(board, name)["id"])}
    kw = {"caller": caller}
    if opener is not None:
        kw["opener"] = opener
    rows: List[dict] = []
    for b in sorted(waits_on(board, sid)):
        brow = board.show(b)
        if milestone._frame_of(brow, name) or milestone._any_frame(brow):
            continue
        if external_kind(brow, name, kids) != "external":
            continue
        state = external_state(brow)
        reason = f"설계 직전 외부 선행 상태 갱신 — 보드 {b} {brow.get('status') or '-'}"
        row = {"issue": b, "state": state}
        try:
            rid = planner_scheduler.new_request_id(caller)
            dry = client.external_pred(conn, frame, b, state, dry_run=True,
                                       request_id=f"{rid}:dry", reason=reason,
                                       title=str(brow.get("title") or b)[:EXTERNAL_LINE_MAX],
                                       provides="-", **kw)
            prev = dry.get("previous") if isinstance(dry.get("previous"), dict) else None
            if not prev:
                rows.append({**row, "result": "not_recorded"})
                continue
            if prev.get("state") == state:
                rows.append({**row, "result": "unchanged"})
                continue
            ans = client.external_pred(conn, frame, b, state, request_id=rid,
                                       reason=reason, **kw)
        except (Refused, Unreachable, ValueError) as exc:
            rows.append({**row, "result": "failed", "error": str(exc) or type(exc).__name__,
                         "code": planner_scheduler.code_of(exc)
                         if isinstance(exc, Refused) else ""})
            continue
        rows.append({**row, "result": "updated", "action_id": ans.get("action_id")})
        audit = audit_text(ans, reason=reason, caller=caller, approved_by=DEP_RECORD,
                           effects=[f"external:{b}={state}"])
        try:
            board.comment(sid, audit)
        except MilestoneError as exc:
            rows[-1]["error"] = f"gds6 updated, audit comment not written: {exc}"
    return rows


def retry_pending(board, name: str, scope: str, *, reason: str, conn: dict,
                  caller: str = "", client=planner_scheduler, opener=None) -> Optional[dict]:
    """After ``unlock abandon`` closed a scope's run: record the
    prerequisites a :data:`milestone.PREREQ_GDS6_PENDING` left waiting, if
    any (None when none wait). Never raises -- the abandon stands whatever
    happens here; a failure is ``{error, code}`` in the answer, to report."""
    try:
        raw = board._board if isinstance(board, milestone._Snapshot) else board
        waited = milestone.pending_prereqs(milestone._comments(raw, scope))
        if not waited:
            return None
        return record_prereqs(raw, name, scope, waited, conn=conn, caller=caller,
                              reason=f"unlock abandon 뒤 대기 중이던 선행 기록 — {reason}"[:500],
                              client=client, opener=opener)
    except Exception as exc:   # noqa: BLE001 -- the abandon is done; report, never undo
        return {"scope": scope, "gds6": "failed", "error": str(exc),
                "code": getattr(exc, "code", "") or ""}


class BoardIncomplete(MilestoneError):
    """gds6 wrote the action and the board did not take every write after it:
    the audit comment (which the limits and revert read) or an effect may be
    missing. ``pending`` are the ``claunch beads`` calls not made, in order;
    ``done`` the ones made; ``audit`` is the exact comment text to post again
    for ``action_id``; ``board`` the board block the call meant to write."""

    def __init__(self, error: str, *, action_id: str, answer: dict, audit: str,
                 pending: List[str], done: Optional[List[str]] = None,
                 board: Optional[dict] = None):
        super().__init__(f"gds6 written ({action_id}), board not: {error}")
        self.action_id = action_id
        self.answer = answer
        self.audit = audit
        self.pending = pending
        self.done = list(done or [])
        self.board = board or {}


def _apply(steps: list, answer: dict, audit: str, board: Optional[dict] = None) -> None:
    for i, (label, run) in enumerate(steps):
        try:
            run()
        except MilestoneError as exc:
            raise BoardIncomplete(str(exc), action_id=str(answer.get("action_id") or ""),
                                  answer=answer, audit=audit,
                                  pending=[lbl for lbl, _ in steps[i:]],
                                  done=[lbl for lbl, _ in steps[:i]],
                                  board=board) from None


# --------------------------------------------------------------------------- #
# a scope that moved to another milestone (claunch-zgrbz)
# --------------------------------------------------------------------------- #

def board_block(answer: dict) -> Optional[dict]:
    """gds6-0qw1.25's ``board`` block of a move-after / defer / revert answer
    (``{from, to|null, action, after, dependents}``), or None when the answer
    has none (a gds6 from before it)."""
    b = answer.get("board") if isinstance(answer, dict) else None
    return b if isinstance(b, dict) and b.get("action") else None


def key_of(spec: str, frame: str) -> str:
    """The board key gds6's milestone spec gives a frame: ``spec:<spec>:<frame>``."""
    return f"spec:{spec}:{frame}" if spec and frame else ""


def milestone_specs(conn: dict, *, opener=None) -> Dict[str, str]:
    """``{milestone: spec name}`` from gds6's ``GET /api/milestones``; ``{}``
    when it cannot be read (the move is then recorded without the new key,
    and ``reconcile`` on the new milestone links it later)."""
    try:
        data = read_milestones(conn, opener=opener)
    except (planner_http.Unreachable, planner_http.Refused, ValueError, MilestoneError):
        return {}
    return {str(m.get("milestone")): str(m.get("spec_name") or "")
            for m in data.get("milestones") or [] if isinstance(m, dict)}


def read_milestones(conn: dict, *, opener=None) -> dict:
    """gds6's ``GET /api/milestones``: every milestone with its spec name and
    scopes (``frame_id``, ``position``, ``after``). Refused when the answer
    has no milestone list."""
    kw = {"opener": opener} if opener is not None else {}
    data = planner_http.get(conn["server"], conn["workspace"], MILESTONES_PATH,
                            timeout=MILESTONES_TIMEOUT, session=conn.get("session") or "", **kw)
    if not isinstance(data, dict) or not isinstance(data.get("milestones"), list):
        raise MilestoneError("gds6 GET /api/milestones: no milestone list in the answer")
    return data


#: gds6's milestone placement read (every milestone in one answer).
MILESTONES_PATH = "/api/milestones"
#: It lists every frame of the workspace (shelter-zero: 577); the panel's 3 s
#: is too short for it.
MILESTONES_TIMEOUT = 30.0


def plan_move(answer: dict, frame: str, *, spec_of=None) -> dict:
    """What the board does for a move-after or defer answer:
    ``{action, dest, spec, key, dependents}``.

    The ``board`` block wins when gds6 sent one (``action`` supersede |
    retire | restore | none, ``to.key``; ``dependents`` its list). Without
    it the answer's before/after milestone decides: unchanged is ``none``,
    OUT is ``retire``, another milestone ``supersede`` with the key built
    from ``spec_of(milestone)`` (empty when unknown). ``dependents`` is None
    when gds6 sent none -- the board's own reverse blocks edges stand in."""
    block = board_block(answer)
    if block:
        to = block.get("to") if isinstance(block.get("to"), dict) else None
        deps = block.get("dependents") if isinstance(block.get("dependents"), list) else None
        if to is None:
            return {"action": str(block["action"]), "dest": "OUT", "spec": "", "key": "",
                    "dependents": deps}
        spec = str(to.get("spec") or "")
        return {"action": str(block["action"]),
                "dest": str(to.get("milestone") or spec or "OUT"), "spec": spec,
                "key": str(to.get("key") or key_of(spec, frame)), "dependents": deps}
    if not milestone_changed(answer):
        return {"action": NONE, "dest": "", "spec": "", "key": "", "dependents": None}
    dest = _dest(answer)
    if dest == "OUT":
        return {"action": RETIRE, "dest": "OUT", "spec": "", "key": "", "dependents": None}
    spec = str(spec_of(dest) or "") if spec_of else ""
    return {"action": SUPERSEDE, "dest": dest, "spec": spec, "key": key_of(spec, frame),
            "dependents": None}


def _issue_by_key(board, spec: str, key: str) -> str:
    """The board issue imported under ``key`` (``spec:<spec>:<frame>``), or ""."""
    if not spec or not key:
        return ""
    for r in board.list_label(f"spec:{spec}"):
        if str(r.get("external_ref") or "") == key and r.get("id"):
            return str(r["id"])
    return ""


def _dependents(board, name: str, tgt: dict, scope: str, plan: dict) -> List[dict]:
    """The scopes of this milestone that wait on ``scope``: gds6's
    ``board.dependents`` when it sent them, else the board's reverse blocks
    edges. ``[{scope, frame, milestone, key, order_broken}]``; only open
    scopes of this milestone are named (the others are not this board's)."""
    by_frame = tgt["frames"]
    rows: List[dict] = []
    if plan.get("dependents") is not None:
        for d in plan["dependents"]:
            if not isinstance(d, dict):
                continue
            frame = str(d.get("frame") or "")
            rows.append({"scope": by_frame.get(frame, ""), "frame": frame,
                         "milestone": str(d.get("milestone") or ""),
                         "key": str(d.get("key") or ""),
                         "order_broken": d.get("order_broken")})
    else:
        frames = {i: f for f, i in by_frame.items()}
        for d in board.show(scope).get("dependents") or []:
            if not isinstance(d, dict) or d.get("dependency_type", "blocks") != "blocks":
                continue
            sid = str(d.get("id") or "")
            if sid and sid in frames:
                rows.append({"scope": sid, "frame": frames[sid], "milestone": "",
                             "key": "", "order_broken": None})
    return rows


def _prereqs(board, name: str, tgt: dict, scope: str) -> tuple:
    """``(inside, outside)``: the open issues ``scope`` waits on (blocks
    edges), split by whether they are scopes of this milestone (claunch-apctp).
    ``bd close`` refuses an issue with an open blocker, and a scope that
    leaves the milestone no longer waits on this milestone's scopes, so the
    inside ones are the edges the move takes off. The outside ones (another
    epic's issues) are not this milestone's to take off: they stay, and the
    close they block is reported, not forced."""
    # ``show``, not the list row: ``bd list --json`` carries no edges (only
    # ``dependency_count``); ``show`` names each with its status.
    shown = board.show(scope)
    status = {str(d.get("id") or d.get("depends_on_id") or ""): d.get("status")
              for d in shown.get("dependencies") or [] if isinstance(d, dict)}
    kids = {r["id"]: r for r in milestone.children(board, name, tgt["epic"])}
    inside: List[str] = []
    outside: List[str] = []
    for p in dict.fromkeys(_ids(shown)):
        if p == scope or p == tgt["epic"]:
            continue
        st = kids[p].get("status") if p in kids else status.get(p)
        if st is None:
            try:
                st = board.show(p).get("status")
            except MilestoneError:
                st = ""
        if st == "closed":
            continue
        (inside if p in kids else outside).append(p)
    return inside, outside


def _removed_blocks(board, scope: str) -> List[str]:
    """The prerequisite edges the moves since ``scope`` last came back took
    off: the ``- removed blocks:`` lines of its ``SCOPE MOVED`` comments
    after its last ``SCOPE BACK IN MILESTONE`` comment."""
    out: List[str] = []
    for text in milestone._comments(board, scope):
        if text.startswith(SCOPE_BACK):
            out = []
        elif text.startswith(MOVED):
            m = re.search(r"^- removed blocks: (.+?)\s*$", text, re.M)
            if m and m.group(1).strip() != "-":
                out += [x.strip() for x in m.group(1).split(",") if x.strip()]
    return list(dict.fromkeys(out))


def _leave(board, name: str, tgt: dict, scope: str, plan: dict, aid: str) -> tuple:
    """``(effects, steps, info)`` for a scope gds6 moved to another milestone
    or out (claunch-zgrbz): unassigned (``bd close`` refuses an actor that
    is not the assignee -- the exit 1 of shelter-zero-2-2ne), labelled
    :data:`milestone.LABEL_MOVED` (and no longer held), a ``SCOPE MOVED``
    comment with the new key, closed with that reason, freed from the human
    check, linked ``supersedes`` from the new milestone's issue when the
    board has it, and the epic told. The open scopes of this milestone that
    waited on it are held (closing it would read as their prerequisite
    done): the scheduler asks what to do with them; nothing moves them.

    Its own open prerequisites in this milestone are taken off before the
    close (``bd close`` refuses an issue with an open blocker, claunch-apctp)
    and named on the ``SCOPE MOVED`` comment's ``- removed blocks:`` line,
    which :func:`_back` reads to put them back. ``--force`` is not used: it
    skips the assignee check too, which decision 8 rules out. An open
    prerequisite outside this milestone stays and its close fails: the
    caller reports it (``blocked_outside``).

    A scope already labelled moved and still open is a move that stopped
    part way (a refused close): the same steps run again, skipping the
    label, a supersedes link that is there and the epic's note that is
    there."""
    row = tgt["row"]
    worker = str(row.get("assignee") or "")
    labels = milestone._labels(row)
    resume = milestone.LABEL_MOVED in labels
    inside, outside = _prereqs(board, name, tgt, scope)
    target_txt = plan.get("key") or plan.get("dest") or "OUT"
    effects = [f"left {plan.get('dest') or 'OUT'}"]
    if plan.get("key"):
        effects.append(f"moved {plan['key']}")
    steps: list = []
    if worker:
        effects.append(f"unassigned {worker}")
        steps.append((f"update {scope} --assignee ''",
                      lambda: board.update(scope, "--assignee", "")))
    flags = [] if resume else ["--add-label", milestone.LABEL_MOVED]
    if milestone.LABEL_HOLD in labels:
        effects.append("unheld")
        flags += ["--remove-label", milestone.LABEL_HOLD]
    if flags:
        steps.append((f"update {scope} {' '.join(flags)}",
                      lambda: board.update(scope, *flags)))
    note = "\n".join([f"{MOVED} → {target_txt} ({aid or '-'})"
                      + (" (resumed)" if resume else ""),
                      f"- milestone: {plan.get('dest') or 'OUT'}",
                      f"- key: {plan.get('key') or '-'}",
                      f"- worker: {worker or '-'}",
                      f"- removed blocks: {','.join(inside) or '-'}"])
    steps.append((f"comments add {scope} \"{note.splitlines()[0]}\"",
                  lambda: board.comment(scope, note)))
    for p in inside:
        effects.append(f"unblocked {p}")
        steps.append((f"dep remove {scope} {p}", lambda p=p: board.dep_remove(scope, p)))
    why = f"moved → {target_txt} ({aid or '-'})"
    steps.append((f"close {scope} --reason \"{why}\"", lambda: board.close(scope, why)))
    if tgt["check"]:
        def free() -> None:
            deps = _ids(board.show(tgt["check"]))
            if not deps or scope in deps:
                board.dep_remove(tgt["check"], scope)
        steps.append((f"dep remove {tgt['check']} {scope}", free))
    new = _issue_by_key(board, plan.get("spec", ""), plan.get("key", ""))
    if new:
        effects.append(f"superseded-by {new}")
        linked = resume and any(
            isinstance(d, dict) and d.get("id") == new
            and d.get("dependency_type") == "supersedes"
            for d in board.show(scope).get("dependents") or [])
        if not linked:
            steps.append((f"dep add {new} {scope} -t supersedes",
                          lambda: board.dep_add(new, scope, "supersedes")))
    epic_note = f"{SCOPE_LEFT} {scope} → {plan.get('dest') or 'OUT'} ({aid or '-'})"
    told = resume and any(t.startswith(f"{SCOPE_LEFT} {scope} ")
                          for t in milestone._comments(board, tgt["epic"]))
    if not told:
        steps.append((f"comments add {tgt['epic']} \"{epic_note}\"",
                      lambda: board.comment(tgt["epic"], epic_note)))
    deps = _dependents(board, name, tgt, scope, plan)
    open_ids = {r["id"]: r for r in milestone.children(board, name, tgt["epic"])
                if milestone.is_scope(r) and r.get("status") != "closed"}
    for d in deps:
        sid = d["scope"]
        d["held"] = False
        if not sid or sid not in open_ids or sid == scope:
            continue
        d["held"] = True
        if milestone.LABEL_HOLD in milestone._labels(open_ids[sid]):
            continue
        effects.append(f"held {sid}")
        reason = (f"선행 {scope} 가 {plan.get('dest') or 'OUT'} 로 옮겨졌다({aid or '-'}) — "
                  "이 범위를 옮길지 스케줄러가 묻는다")
        steps.append((f"update {sid} --add-label {milestone.LABEL_HOLD}",
                      lambda sid=sid, reason=reason: milestone.hold(board, name, sid, reason,
                                                                    by="claunch unlock")))
    return effects, steps, {"worker": worker, "superseded_by": new, "dependents": deps,
                            "removed_blocks": inside, "blocked_outside": outside,
                            "held_by": (worker if worker and row.get("status") == "in_progress"
                                        else ""),
                            "resumed": resume}


def _board_out(plan: dict, effects: List[str], info: dict) -> dict:
    """The answer's ``board`` field: what the board did, who held the scope,
    the scopes that waited on it."""
    return {"action": plan.get("action") or NONE, "effects": list(effects),
            "to": ({"milestone": plan.get("dest") or "", "spec": plan.get("spec") or "",
                    "key": plan.get("key") or "", "issue": info.get("superseded_by") or ""}
                   if plan.get("action") not in (None, NONE) else None),
            "worker": info.get("worker") or "",
            "dependents": info.get("dependents") or [],
            "removed_blocks": info.get("removed_blocks") or [],
            "blocked_outside": info.get("blocked_outside") or [],
            "notified": ""}


def _notify(notify, worker: str, scope: str, plan: dict, aid: str) -> str:
    """Tell the worker that held ``scope`` it is no longer theirs. ``notify``
    is ``(worker, text) -> str`` (what happened); none: not sent."""
    if notify is None:
        return "not sent: no notifier"
    text = (f"claunch milestone: 범위 {scope} 가 {plan.get('key') or plan.get('dest') or 'OUT'} "
            f"로 옮겨져({aid or 'reconcile'}) 배정이 풀렸다. 그 범위 작업을 멈춘다.")
    try:
        return str(notify(worker, text) or "")
    except Exception as exc:  # noqa: BLE001 - a notice never fails the write
        return f"not sent: {exc}"


def mesh_notifier(session: str):
    """``(worker, text) -> str`` that sends ``text`` as a mesh fyi from
    ``session`` to ``worker`` in a mesh both are members of; the answer says
    where it went or why it did not. Best-effort: the board is already
    written."""
    def send(worker: str, text: str) -> str:
        from . import daemon_client
        if not session:
            return "not sent: not in a managed session"
        client, why = daemon_client.connect_with_diagnosis()
        if client is None:
            return f"not sent: {daemon_client.unreachable_reason(why)}"
        try:
            doc = client.get(f"/api/mesh?view=picker&session={quote(session, safe='')}",
                             timeout=10)
        except daemon_client.DaemonClientError as exc:
            return f"not sent: {exc}"
        for m in (doc or {}).get("meshes") or []:
            them = next((x for x in m.get("members") or []
                         if x.get("session") == worker or x.get("handle") == worker), None)
            if them is None:
                continue
            try:
                client.post(f"/api/mesh/{m['name']}/messages",
                            {"from": session, "to": [them["handle"]], "body": text,
                             "type": "fyi"}, timeout=10)
            except daemon_client.DaemonClientError as exc:
                return f"not sent: {exc}"
            return f"sent to {them['handle']} in mesh {m['name']}"
        return f"not sent: no mesh with {worker}"
    return send


def _find(board, name: str, action_id: str) -> tuple:
    epic = milestone.find_epic(board, name)
    scopes = [r for r in milestone.children(board, name, epic["id"])
              if milestone.is_scope(r) or milestone.is_moved(r)]
    milestone._prefetch(board, [r["id"] for r in scopes])
    for r in scopes:
        for rec in records(milestone._comments(board, r["id"])):
            if rec["action_id"] == action_id:
                return r["id"], rec
    raise MilestoneError(f"{action_id}: no {ACTION} with that id on this milestone's scopes")


def _back(board, name: str, tgt: dict, scope: str, effects: List[str], why: str) -> list:
    """Steps that bring back a scope that moved away: open again with no
    assignee to restore (it is ready), :data:`milestone.LABEL_MOVED` off, the
    human check waiting on it again, the ``supersedes`` link and the holds
    the move put on its dependents undone, and the epic told."""
    steps: list = [(f"update {scope} --status open --remove-label {milestone.LABEL_MOVED}",
                    lambda: board.update(scope, "--status", "open",
                                         "--remove-label", milestone.LABEL_MOVED))]
    have = set(_ids(board.show(scope)))
    for p in _removed_blocks(board, scope):
        if p not in have:
            steps.append((f"dep add {scope} {p} -t blocks",
                          lambda p=p: board.dep_add(scope, p)))
    if tgt["check"]:
        steps.append((f"dep add {tgt['check']} {scope}",
                      lambda: board.dep_add(tgt["check"], scope)))
    for e in effects:
        if e.startswith("superseded-by "):
            new = e.split(" ", 1)[1]
            steps.append((f"dep remove {new} {scope}",
                          lambda new=new: board.dep_remove(new, scope)))
        elif e.startswith("held "):
            sid = e.split(" ", 1)[1]
            steps.append((f"hold {sid} --release",
                          lambda sid=sid: milestone.hold(
                              board, name, sid, f"선행 {scope} 가 돌아왔다({why})",
                              release=True, by="claunch unlock")))
    note = f"{SCOPE_BACK} {scope} ({why})"
    steps.append((f"comments add {tgt['epic']} \"{note}\"",
                  lambda: board.comment(tgt["epic"], note)))
    # on the scope too: the removed-blocks lines before it are spent
    steps.append((f"comments add {scope} \"{note}\"", lambda: board.comment(scope, note)))
    return steps


def revert(board, name: str, action_id: str, *, reason: str, conn: dict,
           approved_by: str = "", caller: str = "", client=planner_scheduler,
           opener=None) -> dict:
    """Revert a recorded defer, move-after or external-pred and undo its board
    effects. gds6 is reverted first: when that is refused (or unreachable)
    the board is left as it was and the error is raised as it is. The
    scheduler may revert its own discretionary action; one a person approved
    needs ``approved_by``. A scope that left the milestone opens again ready
    (no assignee restored) and its ``moved`` label comes off."""
    board = milestone._snapshot(board)
    reason = planner_scheduler.check_reason(reason)
    caller = caller or planner_scheduler.caller_name(conn.get("session") or "")
    scope, rec = _find(board, name, action_id)
    if rec["reverted"]:
        raise MilestoneError(f"{action_id}: already reverted")
    if rec["kind"] not in REVERTIBLE:
        raise MilestoneError(f"{action_id}: a {rec['kind']} cannot be reverted "
                             f"(gds6 reverts {', '.join(REVERTIBLE)})")
    if not approved_by and not _discretionary(rec):
        raise NeedsUser(f"{action_id} was approved by {rec['approved_by']}: "
                        "reverting it is the user's decision")
    kw = {"caller": caller, "reason": reason}
    if opener is not None:
        kw["opener"] = opener
    out = client.revert(conn, action_id, **kw)
    left = any(e.startswith("left") for e in rec["board"])
    tgt = target(board, name, scope, moved=True) if left else None
    text = (f"{REVERTED} {action_id} by {out.get('action_id') or '-'} — {reason}"
            f"\n- caller: {caller}\n- approved by: {approved_by or DISCRETION}")
    steps: list = [(f"comments add {scope} <revert>", lambda: board.comment(scope, text))]
    for e in rec["board"]:
        if e.startswith("dep+"):
            steps.append((f"dep remove {scope} {e[4:]}",
                          lambda other=e[4:]: board.dep_remove(scope, other)))
    if tgt:
        steps += _back(board, name, tgt, scope, rec["board"], f"{action_id} reverted")
    _apply(steps, out, text, {"action": RESTORE if left else NONE,
                              "effects": rec["board"]})
    return {"scope": scope, "action_id": action_id, "answer": out,
            "board": {"action": RESTORE if left else NONE, "effects": rec["board"],
                      "restored": bool(tgt)}}


# --------------------------------------------------------------------------- #
# reconcile: the board against gds6's milestone placement (claunch-zgrbz)
# --------------------------------------------------------------------------- #

#: The action id a reconcile writes where an unlock writes gds6's.
RECONCILE = "reconcile"


def reconcile(board, name: str, *, conn: dict, dry_run: bool = False, notify=None,
              opener=None) -> dict:
    """Make milestone ``name``'s board follow gds6's placement.

    gds6 moves scopes between milestones by three roads -- ``unlock
    move-after``/``defer``, ``milestone-recalc apply`` and a person's ``PUT
    /api/milestones`` -- and only the first answers the board. This reads
    ``GET /api/milestones`` once and, for each open scope of the board whose
    frame gds6 now places elsewhere, does what an unlock that changed the
    milestone does (:func:`_leave`: unassign, ``moved``, close, hold its
    waiting scopes, link the new key's issue). A moved-away scope whose
    frame is back in this milestone opens again (:func:`_back`); one labelled
    moved and still open (a move that stopped part way) gets the rest of its
    steps. A scope of
    this milestone whose key an issue moved away from names is linked
    ``supersedes`` to it -- the import of the new milestone makes a new
    issue under a new key, so this is where the two meet.

    ``dry_run`` writes nothing and answers what it would do, including the
    prerequisite edges it would take off and, under ``errors`` (``predicted``),
    a close an open prerequisite outside this milestone would refuse. A scope
    whose writes fail is reported under ``errors`` with the calls not made;
    the others go on."""
    board = milestone._snapshot(board)
    data = read_milestones(conn, opener=opener)
    own = str(conn.get("milestone") or "")
    where: Dict[str, tuple] = {}
    listed = set()
    for m in data["milestones"]:
        if not isinstance(m, dict):
            continue
        listed.add(str(m.get("milestone") or ""))
        for sc in m.get("scopes") or []:
            if isinstance(sc, dict) and sc.get("frame_id"):
                where[str(sc["frame_id"])] = (str(m.get("milestone") or ""),
                                              str(m.get("spec_name") or ""))
    if not own or own not in listed:
        raise MilestoneError(f"gds6 GET /api/milestones does not list this milestone "
                             f"({own or 'planner.milestone is empty'}): nothing compared")
    epic = milestone.find_epic(board, name)
    kids = milestone.children(board, name, epic["id"])
    checks = [r for r in kids if milestone.is_check(r)]
    frames = {milestone._frame_of(r, name): r["id"] for r in kids
              if (milestone.is_scope(r) or milestone.is_moved(r))
              and milestone._frame_of(r, name)}
    base = {"epic": epic["id"], "check": checks[0]["id"] if checks else "",
            "frames": frames}
    out: dict = {"spec": name, "milestone": own, "dry_run": dry_run, "moved": [],
                 "restored": [], "linked": [], "errors": []}

    def run(entry: dict, steps: list) -> None:
        entry["calls"] = [lbl for lbl, _ in steps]
        if dry_run:
            return
        try:
            _apply(steps, {"action_id": RECONCILE}, "", None)
        except BoardIncomplete as exc:
            err = {"scope": entry["scope"], "error": str(exc),
                   "done": exc.done, "pending": exc.pending}
            if entry.get("blocked_outside"):
                err["blocked_outside"] = entry["blocked_outside"]
            out["errors"].append(err)
            entry["written"] = False
            return
        entry["written"] = True

    for r in kids:
        frame = milestone._frame_of(r, name)
        if not frame:
            continue
        place = where.get(frame)
        open_ = r.get("status") != "closed"
        stopped = milestone.is_moved(r) and open_ and not (place and place[0] == own)
        if (milestone.is_scope(r) and open_) or stopped:
            if place and place[0] == own:
                continue
            dest, spec = place if place else ("OUT", "")
            plan = {"action": SUPERSEDE if place else RETIRE, "dest": dest, "spec": spec,
                    "key": key_of(spec, frame), "dependents": None}
            tgt = dict(base, row=r, frame=frame)
            effects, steps, info = _leave(board, name, tgt, r["id"], plan, RECONCILE)
            entry = {"scope": r["id"], "frame": frame, **_board_out(plan, effects, info),
                     "resumed": bool(info.get("resumed"))}
            if dry_run:
                # what the writes will meet (claunch-apctp): reported before
                # anything is written, not found by the write. bd refuses
                # another actor's unassign of an issue a worker holds
                # in_progress ("held by"), and a close an open blocker holds.
                why = []
                if info.get("held_by"):
                    why.append(f"unassign would be refused: in_progress held by "
                               f"{info['held_by']}")
                if info.get("blocked_outside"):
                    why.append("close would be refused: open prerequisite(s) outside "
                               f"this milestone: {', '.join(info['blocked_outside'])}")
                if why:
                    out["errors"].append({"scope": r["id"], "predicted": True,
                                          "error": "; ".join(why), "done": [],
                                          "pending": [lbl for lbl, _ in steps]})
            run(entry, steps)
            if entry.get("written") and info.get("worker"):
                entry["notified"] = _notify(notify, info["worker"], r["id"], plan, RECONCILE)
            out["moved"].append(entry)
        elif milestone.is_moved(r) and place and place[0] == own:
            effects = _moved_effects(board, r)
            tgt = dict(base, row=r, frame=frame)
            entry = {"scope": r["id"], "frame": frame, "action": RESTORE}
            run(entry, _back(board, name, tgt, r["id"], effects, RECONCILE))
            out["restored"].append(entry)
    out["linked"] = _link_moved(board, name, kids, dry_run=dry_run, errors=out["errors"])
    return out


def _moved_effects(board, row: dict) -> List[str]:
    """``superseded-by <id>`` for each issue that supersedes ``row`` on the
    board, so :func:`_back` takes the link off."""
    return [f"superseded-by {d['id']}" for d in board.show(row["id"]).get("dependents") or []
            if isinstance(d, dict) and d.get("dependency_type") == "supersedes" and d.get("id")]


def _link_moved(board, name: str, kids: List[dict], *, dry_run: bool,
                errors: list) -> List[dict]:
    """Link each moved-away issue whose recorded new key is a scope of this
    milestone: ``dep add <this scope> <moved issue> -t supersedes``, once."""
    mine = {str(r.get("external_ref") or ""): r["id"] for r in kids
            if milestone.is_scope(r) and r.get("external_ref")}
    if not mine:
        return []
    moved = [r for r in board.list_label(milestone.LABEL_MOVED) if r.get("id")]
    milestone._prefetch(board, [r["id"] for r in moved])
    out: List[dict] = []
    for r in moved:
        keys = [_moved_key(t) for t in milestone._comments(board, r["id"]) if t.startswith(MOVED)]
        key = next((k for k in reversed(keys) if k), "")
        new = mine.get(key)
        if not new:
            continue
        if any(d.get("id") == new and d.get("dependency_type") == "supersedes"
               for d in board.show(r["id"]).get("dependents") or [] if isinstance(d, dict)):
            continue
        entry = {"scope": new, "supersedes": r["id"], "key": key}
        if not dry_run:
            try:
                board.dep_add(new, r["id"], "supersedes")
            except MilestoneError as exc:
                errors.append({"scope": new, "error": str(exc), "done": [],
                               "pending": [f"dep add {new} {r['id']} -t supersedes"]})
                continue
        out.append(entry)
    return out


def _moved_key(text: str) -> str:
    """The ``- key:`` of a ``SCOPE MOVED`` comment ("" for ``-``)."""
    m = re.search(r"^- key: (\S+)\s*$", text, re.M)
    return m.group(1) if m and m.group(1) != "-" else ""


# --------------------------------------------------------------------------- #
# stop: a person stops a delivery run (claunch-px83d, gds6-0qw1.68)
# --------------------------------------------------------------------------- #

#: Run states gds6 counts as ended (scheduler-actions.ts: 409 run_ended).
ENDED = ("done", "stopped")


def stop_run_of(board, name: str, target_id: str, *, conn: dict, run: str = "",
                opener=None) -> dict:
    """``{run, scope, frame}`` for ``unlock stop``: ``run`` when given; else
    a scope id's design run (:func:`design_run`); else ``target_id`` read as
    a frame id, whose newest run that has not ended. Raises
    :class:`MilestoneError` when none answers."""
    scope, frame = "", ""
    try:
        tgt = target(board, name, target_id)
        scope, frame = target_id, tgt["frame"]
    except MilestoneError:
        frame = target_id
    if run:
        return {"run": run, "scope": scope, "frame": frame}
    if scope:
        found = design_run(board, scope, conn=conn, opener=opener,
                           row={"frame": frame, "branch": ""})
        if found["run"]:
            return {"run": found["run"], "scope": scope, "frame": frame}
        raise MilestoneError(f"{scope}: no design run found (no DESIGN comment, no run of its "
                             "frame on gds6 that is this scope's, no run in a SCOPE FAILED "
                             "comment); pass --run")
    kw = {"opener": opener} if opener is not None else {}
    listed = planner_http.get(conn["server"], conn["workspace"], "/api/delivery",
                              {"frame_id": frame}, session=conn.get("session") or "", **kw)
    runs = [r for r in listed.get("runs") or []
            if isinstance(r, dict) and r.get("run_id") and str(r.get("status") or "") not in ENDED]
    runs.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    if not runs:
        raise MilestoneError(f"{target_id}: not a scope of {name}, and gds6 has no open run of "
                             "that frame; pass --run")
    return {"run": str(runs[0]["run_id"]), "scope": "", "frame": frame}


def stop_judge(board, name: str, target_id: str, *, reason: str, conn: dict, caller: str,
               run: str = "", client=planner_scheduler, opener=None) -> dict:
    """Ask gds6 whether ``target_id``'s run may be stopped and build the
    person's card for it: ``{run, scope, judgement, embed}``. Nothing is
    written: the scheduler only judges (gds6 answers a session's call with a
    judgement whatever it asks), and the stop is the person's press on the
    card (:mod:`thread_cards_gds6stop`). The card keeps the judgement and the
    ``request_id`` the press will send; the judgement call has its own id."""
    from . import thread_cards_gds6stop as card
    reason = planner_scheduler.check_reason(reason)
    found = stop_run_of(board, name, target_id, conn=conn, run=run, opener=opener)
    kw = {"opener": opener} if opener is not None else {}
    rid = planner_scheduler.new_request_id(caller)
    judgement = client.stop_run(conn, found["run"], caller=caller, reason=reason,
                                request_id=f"{rid}:judge", dry_run=True, **kw)
    embed = card.reference(conn, found["run"], judgement, caller=caller, reason=reason,
                           request_id=rid, scope=found["scope"],
                           board=getattr(board, "cwd", "") if found["scope"] else "")
    if not embed[card.NAME].get("frame") and found["frame"]:
        embed[card.NAME]["frame"] = found["frame"]
    return {"run": found["run"], "scope": found["scope"], "judgement": judgement, "embed": embed}


# -- an agent's stop (claunch-5snza) ------------------------------------------ #

#: The issue-comment prefix of a session joined to an issue it does not hold
#: (daemon/beads.py writes ``JOINED: session <name> was created on ...``).
_JOINED = re.compile(r"^JOINED: session (\S+) ")


def stop_apply(board, name: str, target_id: str, *, reason: str, conn: dict, caller: str,
               run: str = "", request_id: str = "", client=planner_scheduler,
               opener=None) -> dict:
    """Stop ``target_id``'s run as the calling agent session (gds6-0qw1.78):
    no judgement first and no person's card. ``{run, scope, frame, answer,
    result}`` where ``result`` is :func:`planner_scheduler.agent_stop_result`
    of gds6's ``answer``. A refusal (409 job_active, run_ended,
    request_id_reused; 404 no_run; 400 agent_needs_session, caller_mismatch,
    bad_reason) raises ``planner_http.Refused``. A connection without a
    session raises ``ValueError`` before anything is read from gds6
    (claunch-5snza review). The permission ``milestone.run.stop.agent`` is
    claunch's: the CLI checks it before calling this."""
    reason = planner_scheduler.check_reason(reason)
    if not str((conn or {}).get("session") or "").strip():
        raise ValueError("an agent's stop names its session (x-gds6-session); "
                         "this call has none -- run it from a claunch session")
    found = stop_run_of(board, name, target_id, conn=conn, run=run, opener=opener)
    kw = {"opener": opener} if opener is not None else {}
    answer = client.stop_by_agent(conn, found["run"], caller=caller, reason=reason,
                                  request_id=request_id or planner_scheduler.new_request_id(caller),
                                  **kw)
    return {"run": found["run"], "scope": found["scope"], "frame": found["frame"],
            "answer": answer, "result": planner_scheduler.agent_stop_result(answer)}


def _count(value) -> str:
    if isinstance(value, list):
        return str(len(value))
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return "알 수 없음"


def _job(lost: dict) -> str:
    """``<status> <attempts>`` of the run's last job (``abandoned 3/3``),
    ``없음`` when gds6 sent ``null``, ``알 수 없음`` when it sent nothing."""
    value = lost.get("last_job")
    if isinstance(value, dict):
        attempts = value.get("attempts")
        if isinstance(attempts, dict):
            attempts = "/".join(str(attempts.get(k)) for k in ("used", "max") if attempts.get(k) is not None)
        parts = [str(x) for x in (value.get("status"), attempts) if x not in (None, "")]
        return " ".join(parts) or str(value.get("job_id") or "알 수 없음")
    if value is None:
        return "없음" if lost.get("last_job_sent") else "알 수 없음"
    return str(value)


def agent_stop_report(out: dict, session: str, reason: str) -> str:
    """The one-line report of an agent's stop, for the thread, in the form
    gds6-0qw1.78 gives -- ``run.<id> 중단(agent: sched, 이유: ...) -- 열린 질문
    2, 고른 답 1, 마지막 job abandoned 3/3`` -- with the run's scope and frame
    when known (s1433)."""
    where = ", ".join(x for x in (f"scope {out['scope']}" if out.get("scope") else "",
                                  f"frame {out['frame']}" if out.get("frame") else "") if x)
    lost = out["result"]["lost"]
    return (f"run.{out['run']} 중단(agent: {session}, 이유: {reason})"
            + (f" [{where}]" if where else "")
            + f" -- 열린 질문 {_count(lost.get('open_questions'))}, "
              f"고른 답 {_count(lost.get('chosen_answers'))}, "
              f"마지막 job {_job(lost)}")


def agent_stopped_text(out: dict, session: str, reason: str) -> str:
    """The ``STOPPED`` comment on the scope's issue, in the person path's
    form (:func:`thread_cards_gds6stop.stopped_text`) with ``agent:<session>``
    as the one who stopped it."""
    from . import thread_cards_gds6stop as card
    return (f"{card.STOPPED}: run {out['run']} action {out['result']['action_id'] or '-'} "
            f"by agent:{session} — {reason}")


def notice_text(out: dict, session: str) -> str:
    """What a waiting session is told."""
    return f"run.{out['run']} 중단됨 (agent: {session})"


def waiting_sessions(board, scope: str, caller_session: str, extra=()) -> List[str]:
    """The sessions told of an agent's stop: the scope issue's assignee and
    the sessions JOINED to it (claunch-5snza), then ``extra`` (``--notify``),
    without the caller and without repeats. No scope names only ``extra``."""
    names: List[str] = []
    if scope:
        row = board.show(scope)
        if row.get("assignee"):
            names.append(str(row["assignee"]))
        for c in row.get("comments") or []:
            m = _JOINED.match(str(c.get("text") or ""))
            if m:
                names.append(m.group(1))
    names += [str(n).strip() for n in extra if str(n).strip()]
    return [n for n in dict.fromkeys(names) if n != caller_session]
