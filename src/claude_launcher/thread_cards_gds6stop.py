"""The gds6 stop card: a person stops a delivery run from a thread (claunch-px83d).

The scheduler used to leave a run it judged should not go on to the person,
who stopped it on the gds6 delivery tab (ww7, th-16de28 m-155a3fd3). Now
``claunch milestone unlock stop`` asks gds6 for a judgement and posts this
card; the person presses it and the daemon sends the stop to gds6 as the
person. The contract is gds6-0qw1.68 (gds6 bdf98a47, scheduler-actions.ts
``stopRunByPerson``; the CONTRACT AGREED comment on claunch-px83d):

* ``POST /w/<ws>/api/scheduler/runs/<run>/stop`` with ``{caller, reason,
  request_id}``. Without ``caller_kind`` (or with ``dry_run``) it writes
  nothing and answers the judgement: ``200 {written: false, needs_person,
  question, recommendation{choice, why}, evidence{run_id, round,
  round_stage, scan_id, commit_sha}, frame_id, revertible: false}``.
* the person's confirmation adds ``caller_kind: "person", person, expect
  {round, round_stage, scan_id}`` and is sent WITHOUT the session header
  (403 ``person_not_allowed`` otherwise): ``201 {written: true, action_id}``;
  ``409 stale`` with a new judgement when the run moved on; ``409
  run_ended``; the same ``request_id`` again answers ``200 replayed``.

Unlike the decision card, the stored reference is not only an address: it is
the judgement the person is shown -- question, reason, evidence -- and the
``request_id`` that confirmation will send, so what the person saw and what
gds6 checks are one pair (s1433 DECISION, msg-cea4709dcf13). A 409 stale
replaces both in the message's reference (the action's answer carries the
new reference as ``embed``; the threads API writes it, ThreadStore.set_embed).
A read asks gds6 for a fresh judgement under the decision card's deadline
and cache, so the card says when the run ended or moved since.

Only a person acts: the threads API refuses an agent's card action (403),
and this module sends the confirmation with no session header whatever the
daemon's own environment carries. A stop cannot be undone (``revertible:
false``); the card says so. A confirmed stop leaves ``STOPPED`` on the
scope's issue when the card names the scope and its board.

The reference is written only in the object form, by the CLI.
"""
from __future__ import annotations

import datetime
import re
import time
from concurrent.futures import wait
from typing import Any, List, Optional, Tuple

from . import planner_http
from .thread_cards import CardKind, EmbedError, ReadContext, register

NAME = "gds6stop"
SYNTAX = "{gds6stop: {...}} (written by `claunch milestone unlock stop`)"
_WS_RE = re.compile(r"[A-Za-z0-9_.\-]{1,80}")
_RUN_RE = re.compile(r"[A-Za-z0-9_.:\-]{1,120}")
#: The longest text the reference keeps of each field.
TEXT_MAX = 2000
#: The evidence gds6 answers and a confirmation's ``expect`` is taken from.
EVIDENCE = ("run_id", "round", "round_stage", "scan_id", "commit_sha")
EXPECT = ("round", "round_stage", "scan_id")
#: The issue comment of a confirmed stop.
STOPPED = "STOPPED"


def _text(v: Any, limit: int = TEXT_MAX) -> str:
    return str(v if v is not None else "").strip()[:limit]


def evidence_of(raw: Any) -> dict:
    """The evidence fields of a gds6 answer, as stored: ``round`` an int (or
    ``None``), the rest strings or ``None``."""
    raw = raw if isinstance(raw, dict) else {}
    out: dict = {}
    for k in EVIDENCE:
        v = raw.get(k)
        if k == "round":
            out[k] = v if isinstance(v, int) and not isinstance(v, bool) else None
        else:
            out[k] = None if v is None else _text(v, 200)
    return out


def parse_object(raw: dict) -> Optional[dict]:
    g = raw.get(NAME)
    if not isinstance(g, dict):
        return None
    ws, run = _text(g.get("ws"), 200), _text(g.get("run"), 200)
    if not _WS_RE.fullmatch(ws) or not _RUN_RE.fullmatch(run):
        raise EmbedError(f"embed {raw!r} names no gds6 run: a {NAME} reference needs ws and run")
    ref = {"ws": ws, "run": run}
    for k in ("caller", "reason", "request_id", "question", "why", "frame", "scope", "board",
              "action_id", "person", "at"):
        v = _text(g.get(k))
        if v:
            ref[k] = v
    if not ref.get("caller") or not ref.get("reason") or not ref.get("request_id"):
        raise EmbedError(f"a {NAME} reference needs caller, reason and request_id "
                         "(the judgement the person confirms)")
    ref["evidence"] = evidence_of(g.get("evidence"))
    return {NAME: ref}


def parse_token(token: str) -> Optional[dict]:
    if not token.startswith(f"{NAME}:"):
        return None
    raise EmbedError(f"a {NAME} card carries a judgement and is posted by "
                     "`claunch milestone unlock stop`, not written as a token")


def reference(conn: dict, run: str, judgement: dict, *, caller: str, reason: str,
              request_id: str, scope: str = "", board: str = "") -> dict:
    """The stored reference for ``judgement`` (gds6's dry-run answer)."""
    rec = judgement.get("recommendation") if isinstance(judgement.get("recommendation"), dict) else {}
    return parse_object({NAME: {
        "ws": conn["workspace"], "run": run, "caller": caller, "reason": reason,
        "request_id": request_id, "question": judgement.get("question"),
        "why": rec.get("why") or reason, "frame": judgement.get("frame_id"),
        "scope": scope, "board": board, "evidence": judgement.get("evidence")}})


# -- reading ---------------------------------------------------------------------

def _gds6():
    from . import thread_cards_gds6
    return thread_cards_gds6


def _conn(server: str, ws: str) -> dict:
    # The daemon acts for the person (or reads for whoever opens the thread):
    # no session header, whatever its own environment carries.
    return {"server": server, "workspace": ws, "session": ""}


def card_of(ref: dict, server: str, *, state: str, live: Optional[dict] = None,
            status: str = "ok", why: str = "") -> dict:
    """The card for ``ref``: what is stored, the state gds6 answered now
    (``open``, ``ended``, ``stopped``) and, for an open run, the evidence
    gds6 answers now (``moved`` when it is not what the person will confirm)."""
    g = ref[NAME]
    ev = g.get("evidence") or {}
    card = {NAME: {"ws": g["ws"], "run": g["run"]}, "status": status,
            "state": state, "question": g.get("question") or "", "why": g.get("why") or "",
            "reason": g.get("reason") or "", "evidence": ev, "revertible": False,
            "scope": g.get("scope") or "", "action_id": g.get("action_id") or "",
            "person": g.get("person") or "", "at": g.get("at") or "",
            "link": _gds6()._link(server, g["ws"], g.get("frame") or "")}
    if live is not None:
        card["live"] = live
        card["moved"] = any(live.get(k) != ev.get(k) for k in EXPECT)
    if why:
        card["why_not"] = why
    return card


def _fetch(ref: dict, server: str, timeout: float) -> dict:
    from . import planner_scheduler
    g = ref[NAME]
    if g.get("action_id"):
        return card_of(ref, server, state="stopped")
    gm = _gds6()
    key = (NAME, server, g["ws"], g["run"])
    hit = gm.CACHE.get(key)
    if hit is None:
        try:
            ans = planner_scheduler.stop_run(
                _conn(server, g["ws"]), g["run"], caller=g["caller"], reason=g["reason"],
                dry_run=True, request_id=f"{g['request_id']}:read:{int(time.time() * 1000)}",
                opener=gm.OPENER, timeout=timeout)
            hit = {"state": "open", "evidence": evidence_of(ans.get("evidence"))}
        except planner_http.Unreachable as exc:
            return card_of(ref, server, state="open", status="remote", why=f"gds6에 닿지 못했다: {exc}")
        except planner_http.Refused as exc:
            code = planner_scheduler.code_of(exc)
            if exc.status == 409 and code == "run_ended":
                hit = {"state": "ended"}
            else:
                return card_of(ref, server, state="open", status="missing",
                               why=f"gds6가 거절했다: {exc}")
        except Exception as exc:  # noqa: BLE001 -- one card, not the read
            return card_of(ref, server, state="open", status="missing", why=f"gds6를 읽지 못했다: {exc}")
        gm.CACHE.put(key, hit)
    return card_of(ref, server, state=hit["state"], live=hit.get("evidence"))


def resolve(ctx: ReadContext, refs: List[dict], *, budget: Optional[float] = None) -> List[dict]:
    """Every stop card of the page, asked in parallel under the decision
    card's deadline (:data:`thread_cards_gds6.READ_BUDGET`)."""
    gm = _gds6()
    budget = gm.READ_BUDGET if budget is None else budget
    deadline = time.monotonic() + budget
    cards: List[Optional[dict]] = [None] * len(refs)
    futures = {}
    for i, ref in enumerate(refs):
        g = ref[NAME]
        server, why = gm.server_for(g["ws"], wait=max(0.0, deadline - time.monotonic()))
        if not server:
            cards[i] = card_of(ref, "", state="open", status="missing", why=why)
            continue
        futures[gm._POOL.submit(_fetch, ref, server, max(0.1, deadline - time.monotonic()))] = (i, server)
    if futures:
        done, _ = wait(futures, timeout=max(0.0, deadline - time.monotonic()))
        for fut, (i, server) in futures.items():
            if fut in done:
                try:
                    cards[i] = fut.result()
                except Exception as exc:  # noqa: BLE001
                    cards[i] = card_of(refs[i], server, state="open", status="missing", why=str(exc))
            else:
                cards[i] = card_of(refs[i], server, state="open", status="remote",
                                   why=f"gds6가 {budget:g}초 안에 답하지 않았다")
    return [c or card_of(refs[i], "", state="open", status="missing") for i, c in enumerate(cards)]


# -- the person's stop -----------------------------------------------------------

def stopped_text(ref: dict, action_id: str, person: str) -> str:
    """The issue comment of a confirmed stop."""
    g = ref[NAME]
    ev = g.get("evidence") or {}
    commit = f" @ {str(ev.get('commit_sha'))[:12]}" if ev.get("commit_sha") else ""
    return (f"{STOPPED}: run {g['run']} action {action_id} by {person} — "
            f"{ev.get('round_stage') or '?'} 단계 {ev.get('round') if ev.get('round') is not None else '?'}회차, "
            f"scan {ev.get('scan_id') or '-'}{commit} — {g.get('reason') or ''}").rstrip(" —")


def with_board(ref: dict, board: str) -> dict:
    """``ref`` with its board replaced by ``board``: the daemon names where a
    STOPPED note goes (the checkout of the session that posted the card), so
    a path written into the embed never chooses which board a person's press
    writes to. ``""`` writes no note."""
    return {NAME: {**ref[NAME], "board": str(board or "")}}


def _board_comment(ref: dict, text: str) -> str:
    """Write ``text`` on the scope's issue; ``"written"``, ``""`` (the card
    names no scope) or why it could not."""
    g = ref[NAME]
    if not g.get("scope") or not g.get("board"):
        return ""
    from . import milestone
    try:
        milestone.CliBoard(g["board"]).comment(g["scope"], text)
    except Exception as exc:  # noqa: BLE001 -- the stop is written; the board note is not
        return f"failed: {exc}"
    return "written"


def stop(app: Any, ref: dict, body: dict, person: str) -> Tuple[int, dict]:
    """Send the person's stop. Answers ``(200, {result: "stopped", embed,
    card, board})``, ``(409, {result: "stale", embed, card})`` with the new
    judgement and a new request id, ``(409, {result: "ended", card})``, or
    ``(4xx/5xx, {result: "refused"|"unreachable", error})``. ``embed`` is the
    message's reference as it is now; the threads API stores it."""
    from . import planner_scheduler
    gm = _gds6()
    g = ref[NAME]
    server, why = gm.server_for(g["ws"], wait=gm.PICK_TIMEOUT)
    if not server:
        return 404, {"result": "refused", "error": why}
    key = (NAME, server, g["ws"], g["run"])
    try:
        answer = planner_scheduler.stop_run(
            _conn(server, g["ws"]), g["run"], person=person, expect=g.get("evidence") or {},
            caller=g["caller"], reason=g["reason"], request_id=g["request_id"],
            opener=gm.OPENER, timeout=gm.PICK_TIMEOUT)
    except planner_http.Refused as exc:
        gm.CACHE.drop(key)
        b = exc.body if isinstance(exc.body, dict) else {}
        code = planner_scheduler.code_of(exc)
        if exc.status == 409 and code == "stale":
            rid = planner_scheduler.new_request_id(g["caller"])
            new = reference(_conn(server, g["ws"]), g["run"], b, caller=g["caller"],
                            reason=g["reason"], request_id=rid, scope=g.get("scope") or "",
                            board=g.get("board") or "")
            if not new[NAME].get("frame") and g.get("frame"):
                new[NAME]["frame"] = g["frame"]
            return 409, {"result": "stale", "error": str(exc), "embed": new,
                         "card": card_of(new, server, state="open", live=new[NAME]["evidence"])}
        if exc.status == 409 and code == "run_ended":
            return 409, {"result": "ended", "error": str(exc),
                         "card": card_of(ref, server, state="ended")}
        return (exc.status if 400 <= exc.status < 600 else 502), {
            "result": "refused", "error": str(exc), "code": code}
    except planner_http.Unreachable as exc:
        return 502, {"result": "unreachable", "error": f"gds6에 닿지 못했다: {exc}"}
    gm.CACHE.drop(key)
    action_id = str(answer.get("action_id") or "")
    at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    new = {NAME: {**g, "action_id": action_id, "person": person, "at": at}}
    board = _board_comment(ref, stopped_text(ref, action_id, person)) if not g.get("action_id") else ""
    return 200, {"result": "stopped", "replayed": bool(answer.get("replayed")), "answer": answer,
                 "embed": new, "board": board, "card": card_of(new, server, state="stopped")}


def action(app: Any, ref: dict, body: dict, person: str) -> Tuple[int, dict]:
    what = str(body.get("action") or "")
    if what != "stop":
        return 400, {"result": "refused", "error": f"a {NAME} card has one action, stop (not {what!r})"}
    return stop(app, ref, body, person)


KIND = register(CardKind(
    name=NAME, syntax=SYNTAX,
    parse_token=parse_token, parse_object=parse_object,
    owns=lambda r: isinstance(r.get(NAME), dict),
    dedupe=lambda r: (r[NAME]["ws"], r[NAME]["run"]),
    resolve=resolve, action=action))
