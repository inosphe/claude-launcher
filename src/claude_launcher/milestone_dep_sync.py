"""``claunch milestone dep sync`` -- the board's prerequisites against gds6's
for every scope of a milestone at once (claunch-6dyse).

sz-m1 (2026-12-16): three scopes sched assigned stopped one after another
before their design on ``PREREQ MISMATCH`` -- the board waited on
prerequisites gds6 had no record of -- and sched fixed each by hand with
``milestone dep add``, tens of minutes a scope. This reads the difference for
the whole milestone (or the ``--scope`` ids) in one pass and, with
``--apply``, records it through ``dep add``'s own path.

One direction only: a prerequisite the board has and gds6 lacks is recorded;
one gds6 has and the board lacks (``gds6_only``) is reported and never
removed -- removing it changes the design's input, which is a person's call.

* :func:`judge` reads only. gds6 is asked through dry runs (move-after per
  scope that lacks framed prerequisites, external-pred per frameless one);
  a dry run writes nothing in gds6 (issue-gen/src/scheduler-actions.ts: the
  ``dryRun`` return precedes every UPDATE and ``insertAction``) and carries
  a fresh request id, so it never replays an earlier write. The board is not
  written. ``milestone assign`` may call it for one scope before assigning
  (the follow-up issue).
* :func:`apply` judges again, stops with nothing written when the digest of
  what it would write differs from ``expect`` (the list the person saw),
  then calls :func:`milestone_unlock.record_prereqs` per target scope, one at
  a time, reporting each as it goes. A scope gds6's dry run would pull
  forward is skipped (``pulled_forward``) until gds6-0qw1.73 makes move-after
  move back only.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from typing import Callable, Dict, List, Optional

from . import milestone, milestone_unlock as mu, planner_scheduler
from .milestone import MilestoneError
from .planner_http import Refused, Unreachable

#: Exit codes of ``milestone dep sync``. 0, 2 and 64 mean what they mean for
#: ``dep add``; the others are taken from none of the milestone commands'
#: codes (0-12, 64: planner_http.EXIT 0-7, milestone_gds6 8/10/12,
#: cli_milestone.WAIVE_REFUSED 9, milestone.EXIT_PREREQ_MISMATCH 11).
EXIT_OK = 0
EXIT_UNREACHABLE = 2
#: The judgement found prerequisites gds6 lacks (nothing was written).
EXIT_DIFF = 13
#: No difference found, and some scope could not be compared.
EXIT_CANNOT_TELL = 14
#: ``--apply``: the judgement made now is not the one ``--expect`` names.
EXIT_DIGEST_MISMATCH = 15
#: ``--apply``: some target scopes were recorded, others skipped.
EXIT_PARTIAL = 16
#: ``--apply``: no target scope was recorded, all skipped.
EXIT_NONE_RECORDED = 17
EXIT_USAGE = 64

#: The reason a judgement's dry runs carry when no ``--reason`` was given
#: (gds6 takes 1..500 characters on every call, dry runs too).
JUDGE_REASON = "dep sync 판정(dry run) — 기록하지 않는다"
#: Board states :func:`apply` records by default: no worker holds them
#: (an assigned scope -- active, publishing -- is left alone: moving a scope
#: past its design shakes the integrate order).
TARGET_STATES = ("ready", "blocked")
#: The order a scope's board state is read in when ``milestone.state`` lists
#: it under more than one key (held is also blocked or active).
_STATE_ORDER = ("closed", "moved", "deferred", "decision", "held", "active",
                "clerk_wait", "ready", "blocked", "unknown")
#: Preds read states that mean gds6 did not answer at all.
_UNREACHED = ("unreachable", "auth", "refused", "timeout")


class Usage(MilestoneError):
    """A ``--scope`` the milestone has no scope for, a missing gds6 planner."""


def board_states(board, name: str) -> Dict[str, str]:
    """``{scope: state}`` from :func:`milestone.state`, without the clerk's
    and the prerequisites' reads (neither changes what is written here)."""
    st = milestone.state(board, name, clerk={"state": "unset"},
                         prereq=milestone.PREREQ_NOT_READ)
    out: Dict[str, str] = {}
    for key in _STATE_ORDER:
        for sid in st.get(key) or []:
            out.setdefault(str(sid), key)
    return out


def _orders(body: dict) -> Dict[str, List[str]]:
    """gds6's order of every milestone: ``{milestone: [frame, ...]}`` by
    ``position``."""
    out: Dict[str, List[str]] = {}
    for m in body.get("milestones") or []:
        if not isinstance(m, dict):
            continue
        rows = [s for s in m.get("scopes") or [] if isinstance(s, dict) and s.get("frame_id")]
        rows.sort(key=lambda s: (s.get("position") if isinstance(s.get("position"), int)
                                 else 10 ** 9, str(s["frame_id"])))
        out[str(m.get("milestone") or "")] = [str(s["frame_id"]) for s in rows]
    return out


def _frame_of_broken(e) -> str:
    return str(e.get("frame") or e.get("frame_id") or "") if isinstance(e, dict) else str(e or "")


def digest(rows: List[dict]) -> str:
    """What an ``--apply`` of this judgement writes, as 16 hex characters:
    the target scopes and their missing prerequisites. Positions and board
    states are left out, so an unrelated move elsewhere does not stop it."""
    key = sorted((r["scope"], r["frame"],
                  sorted((m["issue"], m.get("frame") or "", m["how"], m.get("state") or "")
                         for m in r["missing"]))
                 for r in rows if r.get("target"))
    return hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()[:16]


def request_id(caller: str, scope: str, missing: List[dict]) -> str:
    """The idempotency key of one scope's record: the same scope and the same
    prerequisites give the same key. gds6 keeps a key only for a write it
    made, so after a refusal (409 open_runs) the same key is tried anew."""
    ids = sorted(f"{m['how']}:{m['issue']}:{m.get('frame') or ''}" for m in missing)
    return f"{caller}:dep-sync:{scope}:{hashlib.sha1(' '.join(ids).encode()).hexdigest()[:12]}"


def _predict(rows: List[dict], orders: Dict[str, List[str]]) -> None:
    """Each recordable scope's position after the ones before it were
    recorded, by the rule gds6-0qw1.73 brings: max(the position now, the
    last new prerequisite in the same milestone + 1). Written into
    ``row["position"]["predicted"]``; a prediction, not gds6's answer."""
    orders = {m: list(o) for m, o in orders.items()}
    for r in rows:
        pos = r.get("position")
        if not pos or not r.get("target") or r.get("preview") not in ("ok", None):
            continue
        m = str(pos.get("milestone") or "")
        order = orders.get(m)
        if not order or r["frame"] not in order:
            continue
        i = order.index(r["frame"])
        rest = [f for f in order if f != r["frame"]]
        hits = [rest.index(x["frame"]) for x in r["missing"]
                if x["how"] == "move-after" and x.get("frame") in rest]
        new = max(i, max(hits) + 1) if hits else i
        rest.insert(new, r["frame"])
        orders[m] = rest
        pos["predicted"] = new


def judge(board, name: str, *, conn: dict, caller: str = "", scopes: Optional[List[str]] = None,
          reason: str = "", read=None, client=planner_scheduler, opener=None) -> dict:
    """Every framed open scope of milestone ``name`` (or the ``scopes``
    named) against gds6's prerequisites. Reads only (see the module).

    Answers ``{state, error, rows, digest, summary}``. ``state`` is ``ok``
    or the preds read's failure (``unreachable``, ``auth``, ``refused``,
    ``timeout``: nothing could be compared, every row is ``cannot_tell``).
    A row: ``{scope, frame, board_state, target, not_target, missing:
    [{issue, frame, how: move-after|external, state, previous?}],
    frameless: [issue], gds6_only: [{issue, frame}], open_run:
    true|false|null, open_runs, preview: ok|pending|refused|unreachable|null,
    code, error, position: {milestone, before, dry_after, predicted,
    pulled_forward, to_end, back} | null, order_broken: [frame],
    cannot_tell: null|{state, error}, notes}``."""
    raw = board
    board = milestone._snapshot(board)
    caller = caller or planner_scheduler.caller_name(conn.get("session") or "")
    reason = planner_scheduler.check_reason(reason or JUDGE_REASON)
    epic = milestone.find_epic(board, name)
    planner = milestone.planner_of(board, epic["id"])
    kids = milestone.children(board, name, epic["id"])
    kid_ids = {str(r["id"]) for r in kids}
    framed = {str(r["id"]): r for r in kids
              if milestone.is_scope(r) and milestone._frame_of(r, name)}
    if scopes:
        unknown = [s for s in scopes if s not in framed]
        if unknown:
            raise Usage(f"not a framed scope of {name}: {' '.join(unknown)}")
    states = board_states(board, name)
    # The same ready set ``claunch milestone ready`` answers (sched assigns
    # from it), less the scopes ``milestone.state`` reads as held: ``ready``
    # answers a held scope too (sz-m1 bw7), which is claunch-stq9c's bug, and
    # no one assigns a held scope (sched, th-10f471 m-4a5381ae).
    ready_ids = {str(r.get("id")) for r in milestone.ready(board, name)
                 if states.get(str(r.get("id"))) != "held"}
    got = (read or milestone._read_preds)(planner)
    body = got.get("body") or {} if got.get("state") == "ok" else {}
    orders = _orders(body)
    rank = {f: (m, i) for m, o in orders.items() for i, f in enumerate(o)}
    picked = [sid for sid in framed if (not scopes or sid in scopes)
              and framed[sid].get("status") != "closed"]
    picked.sort(key=lambda s: (rank.get(milestone._frame_of(framed[s], name), ("~", 10 ** 9)), s))
    kw = {"caller": caller, "reason": reason}
    if opener is not None:
        kw["opener"] = opener

    def fresh() -> str:
        return f"{caller}:{uuid.uuid4().hex[:12]}:judge"

    rows: List[dict] = []
    for sid in picked:
        frame = milestone._frame_of(framed[sid], name)
        row = {"scope": sid, "frame": frame, "board_state": states.get(sid, "unknown"),
               "ready": sid in ready_ids, "design_held": False,
               "target": False, "not_target": "", "missing": [], "frameless": [],
               "gds6_only": [], "open_run": None, "open_runs": [], "preview": None,
               "code": "", "error": "", "position": None, "order_broken": [],
               "cannot_tell": None, "notes": []}
        rows.append(row)
        if got.get("state") != "ok":
            row["cannot_tell"] = {"state": str(got.get("state") or "unset"),
                                  "error": str(got.get("error") or "")}
            continue
        try:
            mm = milestone.prereq_mismatch(board, name, frame, read=lambda _p: got)
        except Exception as exc:  # noqa: BLE001 -- one scope's board read; the rest go on
            mm = {"state": "board_error", "error": str(exc) or type(exc).__name__}
        row["notes"] = list(mm.get("notes") or [])
        if mm["state"] not in ("ok", "mismatch"):
            row["cannot_tell"] = {"state": mm["state"], "error": str(mm.get("error") or "")}
            continue
        row["gds6_only"] = list(mm.get("gds6_only") or [])
        # What ``gds6 design`` holds on (exit 11): either direction differs.
        row["design_held"] = mm["state"] == "mismatch"
        for r in mm.get("board_only") or []:
            st = str((framed.get(r["issue"]) or {}).get("status") or "")
            if not st:
                try:
                    st = str(board.show(r["issue"]).get("status") or "")
                except MilestoneError:
                    st = ""
            row["missing"].append({"issue": r["issue"], "frame": r["frame"], "how": "move-after",
                                   "state": "merged" if st == "closed" else "open"})
        # Frameless prerequisites (claunch-uxf8y): prereq_mismatch leaves them out.
        try:
            blockers = milestone._blocks_of(board.show(sid))
        except MilestoneError as exc:
            row["cannot_tell"] = {"state": "board_error", "error": str(exc)}
            continue
        for b in blockers:
            try:
                brow = board.show(b)
            except MilestoneError:
                continue   # prereq_mismatch's note says so
            if milestone._frame_of(brow, name) or milestone._any_frame(brow):
                continue
            if mu.external_kind(brow, name, kid_ids) != "external":
                row["frameless"].append(b)
                continue
            state = mu.external_state(brow)
            try:
                dry = client.external_pred(conn, frame, b, state, dry_run=True,
                                           request_id=fresh(),
                                           title=str(brow.get("title") or b)[:mu.EXTERNAL_LINE_MAX],
                                           provides=reason[:mu.EXTERNAL_LINE_MAX], **kw)
            except Refused as exc:
                row.update(preview="refused", code=planner_scheduler.code_of(exc), error=str(exc))
                row["missing"].append({"issue": b, "frame": "", "how": "external", "state": state})
                continue
            except (Unreachable, ValueError) as exc:
                row["cannot_tell"] = {"state": "unreachable", "error": str(exc) or "no answer"}
                continue
            prev = dry.get("previous") if isinstance(dry.get("previous"), dict) else None
            if prev and prev.get("state") == state:
                continue
            m = {"issue": b, "frame": "", "how": "external", "state": state}
            if prev:
                m["previous"] = str(prev.get("state") or "")
            row["missing"].append(m)
        after = sorted({m["frame"] for m in row["missing"] if m["how"] == "move-after"})
        if after and row["cannot_tell"] is None:
            try:
                dry = client.move_after(conn, frame, after, dry_run=True, request_id=fresh(), **kw)
            except Refused as exc:
                code = planner_scheduler.code_of(exc)
                if exc.status == 409 and code == "open_runs":
                    row.update(open_run=True, open_runs=mu._open_runs(exc), preview="pending",
                               code=code)
                else:
                    row.update(preview="refused", code=code, error=str(exc))
            except (Unreachable, ValueError) as exc:
                row["cannot_tell"] = {"state": "unreachable", "error": str(exc) or "no answer"}
            else:
                b4 = dry.get("before") if isinstance(dry.get("before"), dict) else {}
                af = dry.get("after") if isinstance(dry.get("after"), dict) else {}
                bp, ap = b4.get("position"), af.get("position")
                ms = str(af.get("milestone") or b4.get("milestone") or "")
                order = orders.get(ms) or []
                same = [f for f in after if f in order]
                pos = {"milestone": ms, "before": bp, "dry_after": ap, "predicted": None,
                       "pulled_forward": isinstance(bp, int) and isinstance(ap, int) and ap < bp,
                       "to_end": not same, "back": (ap - bp) if isinstance(bp, int)
                       and isinstance(ap, int) and ap > bp else 0}
                row.update(position=pos, open_run=False,
                           order_broken=sorted({f for f in map(_frame_of_broken,
                                                                dry.get("order_broken") or [])
                                                if f}))
                if mu.milestone_changed(dry):
                    row.update(preview="refused", code="milestone_changed",
                               error="gds6's dry run moves the scope to another milestone")
                elif dry.get("source_ended"):
                    row.update(preview="refused", code="ended",
                               error="the scope's bundle has ended")
                elif row["preview"] is None:
                    row["preview"] = "ok"
        elif row["missing"] and row["preview"] is None and row["cannot_tell"] is None:
            row["preview"] = "ok"
        if not row["missing"]:
            continue
        if row["cannot_tell"] is not None:
            row["not_target"] = "cannot_tell"
        elif row["board_state"] not in TARGET_STATES:
            row["not_target"] = f"board:{row['board_state']}"
        elif row["open_run"]:
            row["not_target"] = "open_run"
        else:
            row["target"] = True
    _predict(rows, orders)
    return {"state": "ok" if got.get("state") == "ok" else str(got.get("state") or "unset"),
            "error": "" if got.get("state") == "ok" else str(got.get("error") or ""),
            "spec": name, "rows": rows, "digest": digest(rows),
            "summary": summarize(rows, states)}


def summarize(rows: List[dict], states: Optional[Dict[str, str]] = None) -> dict:
    """The counts the summary line shows."""
    states = states or {}
    by_state: Dict[str, int] = {}
    for r in rows:
        by_state[r["board_state"]] = by_state.get(r["board_state"], 0) + 1
    diff = [r for r in rows if r["missing"]]
    pos = [r["position"] for r in diff if r.get("position")]
    broken = sorted({f for r in diff for f in r.get("order_broken") or []})
    frame_scope = {r["frame"]: r["scope"] for r in rows}
    broken_ready = [f for f in broken if states.get(frame_scope.get(f, ""), "") == "ready"]
    ready = [r for r in rows if r.get("ready")]
    return {"ready": len(ready), "ready_held": sum(1 for r in ready if r.get("design_held")),
            "scopes": len(rows), "by_state": by_state,
            "missing": sum(len(r["missing"]) for r in diff), "missing_scopes": len(diff),
            "targets": sum(1 for r in rows if r.get("target")),
            "not_target": sum(1 for r in diff if r.get("not_target")),
            "pulled_forward": sum(1 for p in pos if p["pulled_forward"]),
            "to_end": sum(1 for p in pos if p["to_end"] and not p["pulled_forward"]),
            "moved_back": sum(1 for p in pos if p["back"] and not p["to_end"]),
            "open_run": sum(1 for r in rows if r.get("open_run")),
            "refused": sum(1 for r in diff if r.get("preview") == "refused"),
            "frameless": sum(len(r["frameless"]) for r in rows),
            "gds6_only": sum(len(r["gds6_only"]) for r in rows),
            "cannot_tell": sum(1 for r in rows if r.get("cannot_tell")),
            "order_broken": len(broken), "order_broken_ready": len(broken_ready)}


def judge_exit(j: dict) -> int:
    if j["state"] in _UNREACHED:
        return EXIT_UNREACHABLE
    s = j["summary"]
    if s["missing"]:
        return EXIT_DIFF
    if s["cannot_tell"]:
        return EXIT_CANNOT_TELL
    return EXIT_OK


class _PulledForward(mu.DepRefused):
    pass


def _guard(dry: dict) -> None:
    b4 = dry.get("before") if isinstance(dry.get("before"), dict) else {}
    af = dry.get("after") if isinstance(dry.get("after"), dict) else {}
    bp, ap = b4.get("position"), af.get("position")
    if isinstance(bp, int) and isinstance(ap, int) and ap < bp:
        raise _PulledForward(f"gds6 would move the scope forward ({bp}→{ap}) — skipped until "
                             "gds6-0qw1.73 (move back only); nothing written", "pulled_forward")


def apply(board, name: str, *, conn: dict, reason: str, expect: str, caller: str = "",
          scopes: Optional[List[str]] = None, emit: Callable[[dict], None] = lambda r: None,
          read=None, client=planner_scheduler, opener=None) -> dict:
    """Judge again; when the digest is ``expect``, record each target scope's
    missing prerequisites with :func:`milestone_unlock.record_prereqs`, one
    scope at a time, ``emit`` called with each row as soon as it is done.

    Answers ``{result: digest_mismatch|unreachable|done, judgement, rows,
    recorded, skipped, exit}``. A row's ``result``: ``recorded``,
    ``unchanged``, ``pending`` (409 open_runs: the board's PREREQ GDS6
    PENDING as ``dep add`` writes it), ``refused`` (400 cycle /
    unknown_prereq / order, milestone_changed, ended, scope_without_frame,
    a board write after gds6's), ``pulled_forward``, ``unreachable``; a
    scope that is no target is ``not_target``."""
    reason = planner_scheduler.check_reason(reason)
    caller = caller or planner_scheduler.caller_name(conn.get("session") or "")
    j = judge(board, name, conn=conn, caller=caller, scopes=scopes, reason=reason, read=read,
              client=client, opener=opener)
    out = {"result": "done", "judgement": j, "rows": [], "recorded": [], "skipped": [],
           "exit": EXIT_OK}
    if j["state"] in _UNREACHED:
        out.update(result="unreachable", exit=EXIT_UNREACHABLE)
        return out
    if j["digest"] != expect:
        out.update(result="digest_mismatch", exit=EXIT_DIGEST_MISMATCH)
        return out
    raw = board._board if isinstance(board, milestone._Snapshot) else board
    targets = 0
    for r in j["rows"]:
        if not r["missing"]:
            continue
        row = {"scope": r["scope"], "frame": r["frame"], "missing": r["missing"],
               "position": r["position"], "result": "", "code": "", "error": "",
               "action_id": None}
        if not r["target"]:
            row.update(result="not_target", error=r["not_target"])
            out["rows"].append(row)
            emit(row)
            continue
        targets += 1
        try:
            got = mu.record_prereqs(raw, name, r["scope"], [m["issue"] for m in r["missing"]],
                                    reason=reason, conn=conn, caller=caller,
                                    request_id=request_id(caller, r["scope"], r["missing"]),
                                    client=client, opener=opener, guard=_guard)
        except _PulledForward as exc:
            row.update(result="pulled_forward", code=exc.code, error=str(exc))
        except mu.DepRefused as exc:
            row.update(result="refused", code=exc.code, error=str(exc))
        except mu.BoardIncomplete as exc:
            row.update(result="refused", code="board_incomplete", error=str(exc),
                       action_id=exc.action_id, pending=exc.pending)
        except Unreachable as exc:
            row.update(result="unreachable", error=str(exc) or "no answer")
        except Refused as exc:
            row.update(result="refused", code=planner_scheduler.code_of(exc), error=str(exc))
        except (ValueError, MilestoneError) as exc:
            row.update(result="refused", error=str(exc))
        else:
            if got["gds6"] == "pending":
                row.update(result="pending", code="open_runs",
                           error="open runs " + (", ".join(got["open_runs"]) or "-"))
            else:
                row["result"] = "unchanged" if got["gds6"] in ("unchanged", "none") else "recorded"
                row["action_id"] = (got.get("answer") or {}).get("action_id")
                ans = got.get("answer") or {}
                if isinstance(ans.get("before"), dict) and isinstance(ans.get("after"), dict):
                    row["answer_position"] = {"before": ans["before"].get("position"),
                                              "after": ans["after"].get("position")}
        if row["result"] in ("recorded", "unchanged"):
            out["recorded"].append(r["scope"])
        else:
            out["skipped"].append({"scope": r["scope"], "result": row["result"],
                                   "code": row["code"], "error": row["error"]})
        out["rows"].append(row)
        emit(row)
    if targets and not out["recorded"]:
        out["exit"] = EXIT_NONE_RECORDED
    elif out["skipped"]:
        out["exit"] = EXIT_PARTIAL
    return out


# --------------------------------------------------------------------------- #
# text
# --------------------------------------------------------------------------- #

def _pos_text(p: Optional[dict]) -> str:
    if not p:
        return "-"
    t = f"{p.get('before')}→{p.get('dry_after')}"
    if p.get("predicted") is not None:
        t += f" (예측 {p['predicted']})"
    if p.get("pulled_forward"):
        t += " 앞으로 당겨짐"
    elif p.get("to_end"):
        t += " 마일스톤 끝으로 밀림"
    elif p.get("back"):
        t += f" 뒤로 {p['back']}칸"
    return t


def summary_line(j: dict) -> str:
    s = j["summary"]
    st = ", ".join(f"{k} {v}" for k, v in sorted(s["by_state"].items()))
    return (f"ready {s['ready']}건 중 {s['ready_held']}건이 선행 불일치(지금 배정하면 설계가 "
            f"PREREQ MISMATCH로 멈춤) · 범위 {s['scopes']}({st or '-'}) · gds6에 빠진 선행 {s['missing']}건/"
            f"{s['missing_scopes']}범위(기록 대상 {s['targets']}범위) · 앞으로 당겨짐 "
            f"{s['pulled_forward']} · 마일스톤 끝으로 밀림 {s['to_end']} · 뒤로 밀림 "
            f"{s['moved_back']} · 선행 마일스톤이 뒤라 막힘 {s['order_broken']}(지금 ready "
            f"{s['order_broken_ready']}) · 열린 실행 {s['open_run']} · 판정 불가 "
            f"{s['cannot_tell']} · digest {j['digest']}")


def judge_text(j: dict) -> str:
    lines = [summary_line(j)]
    if j["state"] != "ok":
        lines.append(f"gds6 선행을 읽지 못했다({j['state']}): {j['error'] or '-'} — 전부 판정 불가")
    diff = [r for r in j["rows"] if r["missing"]]
    moved = [r for r in diff if r.get("position")]
    if moved:
        lines.append("순서 변화(gds6 dry run 전→후, 예측은 차례로 기록했을 때 "
                     "max(현재, 가장 뒤 선행+1) 규칙 — gds6-0qw1.73 착지 뒤의 규칙):")
        lines += [f"  {r['scope']}  {_pos_text(r['position'])}" for r in moved]
    if diff:
        lines.append("gds6에 빠진 선행:")
        for r in diff:
            what = ", ".join(f"{m['issue']}({m['frame'] or '-'}) {m['how']} {m['state']}"
                             + (f" (gds6 {m['previous']})" if m.get("previous") else "")
                             for m in r["missing"])
            tail = []
            if r["preview"] == "pending":
                tail.append(f"열린 실행 {', '.join(r['open_runs']) or '-'}(409 보류 예상)")
            elif r["preview"] == "refused":
                tail.append(f"거절 예상 {r['code'] or '-'}")
            if r["not_target"]:
                tail.append(f"대상 아님: {r['not_target']}")
            lines.append(f"  {r['scope']} [{r['board_state']}] {what}"
                         + (f" — {'; '.join(tail)}" if tail else ""))
    fl = [r for r in j["rows"] if r["frameless"]]
    if fl:
        lines.append("frame을 못 찾은 선행(기록 불가 — milestone spec 을 다시 가져오거나 "
                     f"{milestone.LABEL_DIRECT} 라벨):")
        lines += [f"  {r['scope']}: {' '.join(r['frameless'])}" for r in fl]
    g6 = [r for r in j["rows"] if r["gds6_only"]]
    if g6:
        lines.append("gds6에만 있는 선행(기록하지 않는다 — 보드에 더할지는 사람이 정한다):")
        lines += [f"  {r['scope']}: " + ", ".join(f"{g['issue']}({g['frame']})"
                                                 for g in r["gds6_only"])
                  + f" → `claunch beads dep add {r['scope']} <선행> -t blocks`" for r in g6]
    ct = [r for r in j["rows"] if r["cannot_tell"]]
    if ct:
        lines.append("판정 불가:")
        lines += [f"  {r['scope']}: {r['cannot_tell']['state']} {r['cannot_tell']['error'] or ''}"
                  .rstrip() for r in ct]
    if not diff and not ct:
        lines.append("gds6에 빠진 선행이 없다.")
    lines.append("아무것도 쓰지 않았다(판정만). 기록: --apply --reason ... --expect "
                 + j["digest"])
    return "\n".join(lines)


def apply_row_text(row: dict) -> str:
    if row["result"] in ("recorded", "unchanged"):
        ap = row.get("answer_position")
        return (f"{row['scope']}: {row['result']}"
                + (f" ({row['action_id']}" if row.get("action_id") else " (")
                + (f": position {ap['before']}→{ap['after']}" if ap else "") + ")")
    return f"{row['scope']}: 건너뜀 {row['result']}" + (
        f" {row['code']}" if row.get("code") else "") + (
        f" — {row['error']}" if row.get("error") else "")
