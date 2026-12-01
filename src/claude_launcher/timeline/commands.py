"""The Command side: an allow-list of writes the page may ask for.

The page never names a daemon path. It names a command and the ledger event
(or thread / session) it acts on; this module checks the request against the
ledger (the event exists, is a decision of the right source and still open,
the option is one the record offers) and builds the daemon call itself. A
command not listed in :data:`COMMANDS` is refused (claunch-al7b9 D3 Q5).

Approval requests (th-4c735a 2026-11-10, claunch-al7b9.2): ``kill.answer``,
``spawn.answer`` (spawn and resume), ``restart.answer`` and ``adopt.answer``
(claunch-v5cav.2.1) post to the same daemon paths the dashboard's notice
cards do. ``adopt.answer`` is taken only from the user: a command whose
declared actor is anything else is refused with 403 before the daemon is
called (the daemon's approve endpoint itself does not tell callers apart). Plan and wrapup decisions are
taken in the session's own panes; the page opens those panes instead.
Still not listed: reposync approvals and mesh join/wire requests (the ledger
does not collect them).

Every command, accepted or refused by the daemon, is written to the ledger's
``commands`` table; an accepted command on a decision marks it closed by the
user (the evidence D1's ● needs).
"""
from __future__ import annotations

import json
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import quote

from .client import DaemonClient, DaemonError
from .ledger import Ledger


class CommandError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _q(s: str) -> str:
    return quote(str(s), safe="")


def _open_decision(ledger: Ledger, key: str, source: str) -> Tuple[Any, dict]:
    row = ledger.event(key or "")
    if row is None or row["kind"] != "decision" or row["source"] != source:
        raise CommandError(404, f"no {source} decision {key!r} in the ledger")
    if row["state"] != "open":
        raise CommandError(409, f"{key} is already closed ({row['closer'] or row['state']})")
    return row, json.loads(row["payload"] or "{}")


def _text(body: dict, field: str = "text", required: bool = True, limit: int = 20000) -> str:
    v = str(body.get(field) or "").strip()
    if required and not v:
        raise CommandError(400, f"'{field}' is required")
    if len(v) > limit:
        raise CommandError(400, f"'{field}' is longer than {limit} characters")
    return v


# -- builders: (ledger, body) -> (daemon path, daemon body, event key, target) --

def gate_answer(ledger: Ledger, body: dict):
    row, p = _open_decision(ledger, body.get("key"), "gate")
    card = p.get("card") or {}
    kind = card.get("kind") or p.get("gate_kind")
    base = {"cwd": p.get("cwd"), "scope": p.get("scope"), "node": card.get("instance")}
    reason = _text(body, "reason", required=False, limit=4000)
    option = str(body.get("option") or "")
    names = [o.get("name") if isinstance(o, dict) else str(o) for o in card.get("options") or []]
    if kind in ("choose", "ask"):
        if option not in names:
            raise CommandError(400, f"option must be one of {names}")
        if kind == "ask" and option == "reframe" and not reason:
            raise CommandError(400, "reframe needs a reason: say what the options miss")
        if kind == "ask":
            return "/api/cflow2/approve", {**base, "decision": option, "reason": reason}, row["key"], row["session"]
        return "/api/cflow2/select", {**base, "option": option, "reason": reason}, row["key"], row["session"]
    if kind in ("loop_limit", "visit_limit"):
        extra: Dict[str, Any] = {}
        if option == "stop":
            extra["stop"] = True
        else:
            try:
                extra["by"] = max(1, min(100, int(option)))
            except ValueError:
                raise CommandError(400, "option must be 'stop' or a number of iterations")
        if kind == "visit_limit":
            extra["visits"] = True
        return "/api/cflow2/extend", {**base, **extra}, row["key"], row["session"]
    if kind == "move":
        if option not in ("approve", "deny"):
            raise CommandError(400, "option must be 'approve' or 'deny'")
        return ("/api/cflow2/move/resolve",
                {"cwd": p.get("cwd"), "scope": p.get("scope"), "decision": option, "reason": reason},
                row["key"], row["session"])
    raise CommandError(400, f"a '{kind}' gate has no answer from here; open the run page")


def qa_answer(ledger: Ledger, body: dict):
    row, p = _open_decision(ledger, body.get("key"), "qa")
    labels = [o.get("label") for o in p.get("options") or [] if isinstance(o, dict)]
    redis = (p.get("rediscuss") or {}).get("label") if isinstance(p.get("rediscuss"), dict) else None
    allowed = labels + ([redis] if redis else [])
    choices = [str(c) for c in body.get("choices") or []]
    bad = [c for c in choices if c not in allowed]
    if bad:
        raise CommandError(400, f"unknown choices {bad}; allowed: {allowed}")
    text = _text(body, required=not choices)
    return (f"/api/qa/{_q(p['id'])}/answer",
            {"revision": p.get("revision"), "text": text, "choices": choices},
            row["key"], row["session"])


def ask_answer(ledger: Ledger, body: dict):
    row, p = _open_decision(ledger, body.get("key"), "ask")
    ask_type = p.get("ask_type") or "text"
    text = _text(body, required=(ask_type == "text"), limit=8000)
    out: Dict[str, Any] = {}
    if ask_type == "approve":
        d = body.get("decision")
        if d not in ("approve", "deny"):
            raise CommandError(400, "decision must be 'approve' or 'deny'")
        out["decision"] = d
    elif ask_type == "choice":
        d = body.get("decision")
        if d not in (p.get("choices") or []):
            raise CommandError(400, f"decision must be one of {p.get('choices')}")
        out["decision"] = d
    if text:
        out["text"] = text
    return (f"/api/threads/{_q(p['thread'])}/asks/{int(p['seq'])}/answer", out,
            row["key"], row["session"])


def thread_reply(ledger: Ledger, body: dict):
    tid = str(body.get("thread") or "")
    if not tid.startswith("th-"):
        raise CommandError(400, "'thread' must be a thread id (th-...)")
    return f"/api/threads/{_q(tid)}/messages", {"text": _text(body)}, None, tid


def thread_ack(ledger: Ledger, body: dict):
    """Mark a thread report read. Demo-only: nothing is sent to the daemon,
    which keeps no per-person read mark for threads; the ledger records it."""
    row, _ = _open_decision(ledger, body.get("key"), "thread")
    return None, {}, row["key"], row["session"]


def session_input(ledger: Ledger, body: dict):
    name = str(body.get("session") or "")
    if name not in ledger.refs("sessions"):
        raise CommandError(404, f"no session {name!r} in the ledger")
    return f"/api/sessions/{_q(name)}/deliver", {"text": _text(body)}, None, name


def kill_answer(ledger: Ledger, body: dict):
    """Approve or reject an agent's request to end a session (th-4c735a
    2026-11-10, the kill part of claunch-al7b9.2). The daemon path is the one
    the dashboard's kill card posts to (``app.js`` killGatePost); the ledger
    must still hold the request as open, so a request answered elsewhere is
    refused here with 409 rather than sent again."""
    row, p = _open_decision(ledger, body.get("key"), "kill")
    decision = str(body.get("decision") or "")
    if decision not in ("approve", "reject"):
        raise CommandError(400, "decision must be 'approve' or 'reject'")
    rid = row["key"].split(":", 1)[1]
    return f"/api/kill-requests/{_q(rid)}/{decision}", {}, row["key"], row["session"]


def spawn_answer(ledger: Ledger, body: dict):
    """An agent's request for a new session (or to resume one): the answers
    the dashboard's spawn card offers (``app.js`` spawnGateButtons) except
    Manual, which is a form and stays on the dashboard."""
    row, p = _open_decision(ledger, body.get("key"), "spawn")
    decision = str(body.get("decision") or "")
    allowed = ("approve", "spawn", "reject", "extend") if p.get("kind") == "resume" \
        else ("approve", "reject", "extend")
    if decision not in allowed:
        raise CommandError(400, f"decision must be one of {list(allowed)}")
    rid = row["key"].split(":", 1)[1]
    return f"/api/spawn-requests/{_q(rid)}/{decision}", {}, row["key"], row["session"]


def adopt_answer(ledger: Ledger, body: dict):
    """Approve or reject an agent's request to adopt a session as its child
    (claunch-v5cav.2.1). Same daemon paths as the dashboard's adopt card
    (``app.js`` adoptGatePost); the ledger must still hold it as open."""
    row, _ = _open_decision(ledger, body.get("key"), "adopt")
    decision = str(body.get("decision") or "")
    if decision not in ("approve", "reject"):
        raise CommandError(400, "decision must be 'approve' or 'reject'")
    rid = row["key"].split(":", 1)[1]
    return f"/api/adopt-requests/{_q(rid)}/{decision}", {}, row["key"], row["session"]


# Commands a person alone may give. The actor is what the timeline request
# declared (``service.request_actor``; no declaration is the dashboard user).
USER_ONLY = frozenset({"adopt.answer"})


def restart_answer(ledger: Ledger, body: dict):
    """A session's request to restart the daemon. The daemon holds one at a
    time, so the path names no id; the ledger still has to hold this one as
    open. Approve sends no options: a PTY host on older code makes the daemon
    refuse with 409 and the dashboard card offers the two ways on from there."""
    row, _ = _open_decision(ledger, body.get("key"), "restart")
    decision = str(body.get("decision") or "")
    if decision not in ("approve", "reject", "extend"):
        raise CommandError(400, "decision must be 'approve', 'reject' or 'extend'")
    return f"/api/daemon/restart-request/{decision}", {}, row["key"], row["session"]


def decision_ignore(ledger: Ledger, body: dict):
    """Ignore a decision, or take the mark off (user, 2026-11-15 th-e526d4:
    「무시하고 싶은 '결정'도 ... 쉬프트+화살표에 선택되지 않도록 ignore 버튼」).
    The decision keeps its place on the canvas and in the full ←/→ walk, so
    nothing is sent to the daemon and the decision's own state does not move —
    only the ledger's ignore table is written."""
    key = str(body.get("key") or "")
    if not key:
        raise CommandError(400, "key is required")
    row = ledger.event(key)
    if row is None or row["kind"] != "decision":
        raise CommandError(404, f"no decision with key {key}")
    raw = body.get("ignored")
    on = True if raw is None else bool(raw)
    ledger.set_ignored(key, on)
    return None, {"key": key, "ignored": on}, None, row["session"]


COMMANDS: Dict[str, Callable] = {
    "gate.answer": gate_answer,
    "qa.answer": qa_answer,
    "ask.answer": ask_answer,
    "thread.reply": thread_reply,
    "thread.ack": thread_ack,
    "decision.ignore": decision_ignore,
    "session.input": session_input,
    "kill.answer": kill_answer,
    "spawn.answer": spawn_answer,
    "restart.answer": restart_answer,
    "adopt.answer": adopt_answer,
}


async def run(client: DaemonClient, ledger: Ledger, name: str, body: dict) -> dict:
    builder = COMMANDS.get(name)
    if builder is None:
        raise CommandError(403, f"command {name!r} is not on the allow-list")
    if name in USER_ONLY:
        from ..daemon import actors
        declared = actors.parse_header(getattr(client, "actor", actors.USER))
        if declared is None or declared["kind"] != actors.USER:
            raise CommandError(403, f"command {name!r} is taken only from the user "
                                    f"(actor {getattr(client, 'actor', None)!r})")
    path, dbody, key, target = builder(ledger, body)
    if path is None:  # local-only command
        seq = await ledger.a_log_command(name, target or "", key, dbody, True, {"local": True})
        return {"ok": True, "command": name, "seq": seq, "daemon_path": None, "response": {"local": True}}
    if name == "restart.answer":
        # the path names no id: answer only while this request holds the slot
        cur = (await client.get("/api/daemon/restart-request") or {}).get("request") or {}
        if f"restart:{cur.get('id')}" != key or (cur.get("status") or "pending") != "pending":
            raise CommandError(409, "this restart request no longer holds the daemon's request slot")
    try:
        resp = await client.post(path, dbody)
        ok = True
    except DaemonError as exc:
        resp = {"status": exc.status, "error": str(exc), "body": exc.body}
        ok = False
    seq = await ledger.a_log_command(name, target or "", key, dbody, ok, resp)
    return {"ok": ok, "command": name, "seq": seq, "daemon_path": path, "response": resp}
