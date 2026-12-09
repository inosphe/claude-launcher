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

Nothing here answers a person's question: gds6 refuses ``close-abandoned``
on a run waiting on one (``409 waiting_human``), and so does :func:`judge`
on a scope with the decision-wait label.
"""
from __future__ import annotations

import json
import re
from typing import Dict, List, Optional

from . import milestone, planner_http, planner_scheduler
from .milestone import MilestoneError

#: The board comment of one recorded gds6 scheduler action.
ACTION = "SCHEDULER ACTION"
#: The board comment of a reverted one.
REVERTED = "SCHEDULER ACTION REVERTED"
#: The epic's comment when a scope leaves (or comes back to) the milestone.
SCOPE_LEFT = "SCOPE LEFT MILESTONE"
SCOPE_BACK = "SCOPE BACK IN MILESTONE"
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
REVERTIBLE = ("defer", "move-after")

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


def target(board, name: str, scope: str) -> dict:
    """``{row, frame, epic, check, frames}``: the scope, its planner frame,
    the epic, the human check's id and every framed scope's ``{frame: id}``."""
    row = milestone._scope(board, name, scope)
    epic = milestone.find_epic(board, name)
    kids = milestone.children(board, name, epic["id"])
    checks = [r for r in kids if milestone.is_check(r)]
    frames = {milestone._frame_of(r, name): r["id"] for r in kids
              if milestone.is_scope(r) and milestone._frame_of(r, name)}
    return {"row": row, "frame": milestone._frame_of(row, name), "epic": epic["id"],
            "check": checks[0]["id"] if checks else "", "frames": frames}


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
                                      {"frame_id": frame}, **kw)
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
        caller: str = "", client=planner_scheduler, opener=None) -> dict:
    """One defer / move-after / abandon on ``scope``: dry run, :func:`judge`
    (skipped when ``approved_by`` names who approved), the real call, the
    board's audit comment and its board effects. Raises :class:`NeedsUser`
    when the call is outside the discretion, with nothing written."""
    board = milestone._snapshot(board)
    if op not in OPS:
        raise MilestoneError(f"unlock: unknown op {op!r} ({', '.join(OPS)})")
    reason = planner_scheduler.check_reason(reason)
    caller = caller or planner_scheduler.caller_name()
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
    if changed:
        effects.append(f"left {_dest(real)}")
    elif op == "move-after":
        have = set(_ids(row))
        for f in after_frames:
            other = tgt["frames"].get(f)
            if other and other != scope and other not in have:
                effects.append(f"dep+{other}")
    audit = audit_text(real, reason=reason, caller=caller, approved_by=approved_by,
                       effects=effects)
    steps = [(f"comments add {scope} <audit>", lambda: board.comment(scope, audit))]
    for e in effects:
        if e.startswith("dep+"):
            steps.append((f"dep add {scope} {e[4:]} -t blocks",
                          lambda other=e[4:]: board.dep_add(scope, other)))
    if changed:
        steps += _leave_steps(board, tgt, scope, real)
    _apply(steps, real, audit)
    return {"scope": scope, "op": op, "answer": real, "milestone_changed": changed,
            "board": effects, "written": True}


class BoardIncomplete(MilestoneError):
    """gds6 wrote the action and the board did not take every write after it:
    the audit comment (which the limits and revert read) or an effect may be
    missing. ``pending`` are the ``claunch beads`` calls not made, in order;
    ``audit`` is the exact comment text to post again for ``action_id``."""

    def __init__(self, error: str, *, action_id: str, answer: dict, audit: str,
                 pending: List[str]):
        super().__init__(f"gds6 written ({action_id}), board not: {error}")
        self.action_id = action_id
        self.answer = answer
        self.audit = audit
        self.pending = pending


def _apply(steps: list, answer: dict, audit: str) -> None:
    for i, (label, run) in enumerate(steps):
        try:
            run()
        except MilestoneError as exc:
            raise BoardIncomplete(str(exc), action_id=str(answer.get("action_id") or ""),
                                  answer=answer, audit=audit,
                                  pending=[lbl for lbl, _ in steps[i:]]) from None


def _leave_steps(board, tgt: dict, scope: str, answer: dict) -> list:
    """The scope left the milestone: closed on the board, no longer waited on
    by the human check, and the epic says so."""
    aid = answer.get("action_id")
    why = f"{SCOPE_LEFT} → {_dest(answer)} ({aid})"
    steps = [(f"close {scope} --reason \"{why}\"", lambda: board.close(scope, why))]
    if tgt["check"]:
        def free() -> None:
            deps = _ids(board.show(tgt["check"]))
            if not deps or scope in deps:
                board.dep_remove(tgt["check"], scope)
        steps.append((f"dep remove {tgt['check']} {scope}", free))
    note = f"{SCOPE_LEFT} {scope} → {_dest(answer)} ({aid})"
    steps.append((f"comments add {tgt['epic']} \"{note}\"",
                  lambda: board.comment(tgt["epic"], note)))
    return steps


def _find(board, name: str, action_id: str) -> tuple:
    epic = milestone.find_epic(board, name)
    scopes = [r for r in milestone.children(board, name, epic["id"]) if milestone.is_scope(r)]
    milestone._prefetch(board, [r["id"] for r in scopes])
    for r in scopes:
        for rec in records(milestone._comments(board, r["id"])):
            if rec["action_id"] == action_id:
                return r["id"], rec
    raise MilestoneError(f"{action_id}: no {ACTION} with that id on this milestone's scopes")


def revert(board, name: str, action_id: str, *, reason: str, conn: dict,
           approved_by: str = "", caller: str = "", client=planner_scheduler,
           opener=None) -> dict:
    """Revert a recorded defer or move-after and undo its board effects. The
    scheduler may revert its own discretionary action; one a person approved
    needs ``approved_by``."""
    board = milestone._snapshot(board)
    reason = planner_scheduler.check_reason(reason)
    caller = caller or planner_scheduler.caller_name()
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
    tgt = target(board, name, scope) if any(e.startswith("left") for e in rec["board"]) \
        else None
    board.comment(scope, f"{REVERTED} {action_id} by {out.get('action_id') or '-'} — {reason}"
                         f"\n- caller: {caller}\n- approved by: {approved_by or DISCRETION}")
    for e in rec["board"]:
        if e.startswith("dep+"):
            board.dep_remove(scope, e[4:])
        elif e.startswith("left"):
            board.reopen(scope)
            if tgt and tgt["check"]:
                board.dep_add(tgt["check"], scope)
            if tgt:
                board.comment(tgt["epic"], f"{SCOPE_BACK} {scope} ({action_id} reverted)")
    return {"scope": scope, "action_id": action_id, "answer": out, "board": rec["board"]}
