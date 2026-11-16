"""Context summaries, stage 2 (claunch-5cijd.2): the structured events
between the user and a session, read from the stores that own them.

Five kinds, one per record type:

- ``thread``      a message of one of the session's threads (:mod:`..threads.store`)
- ``thread_ask``  the session's ask in a thread, and the user's answer to it
- ``qa``          a QA question and its answer (:mod:`..qa.store`)
- ``plan``        a decision node of the session's plan (:mod:`..plan.store`)
- ``gate``        a gate of the session's cflow v2 runs: an ask (``ask2-...``)
                  or a choice a person may take (:mod:`..cflow2.store`)

The store's record is the source. Nothing here parses a transcript: a
delivery typed in mid-turn has another shape there (claunch-5cijd.1 R2), and
an answer is a change to the store's row, which a transcript never shows.

Every reader in this module is a pure function from store rows to event
dictionaries (``thread_events``, ``qa_events``, ``plan_events``,
``gate_events``); :class:`Collector` calls the stores and files the result in
the ledger (:meth:`..ctxsum_store.Ledger.upsert_event`). No LLM and no Jev
call is made here.

Identity. An event is ``(session, kind, key)`` and is filed once; a later
read updates that row (an answer arrived, a question was reworded):

==========  ==========================================================
kind        key
==========  ==========================================================
thread      the message id ``m-...`` (``seq:<n>`` for a row without one)
thread_ask  the message id ``m-...``
qa          the question id ``qa-...``
plan        ``<run>/<round>/<node id>``
gate        an ask: its id ``ask2-...``; a choice: ``<run id>:<instance>``
==========  ==========================================================

One gate can be on record in two stores: a run's gate the session posted
into a thread (``thread_ask`` with ``gate``) is the run's ask or choice and a
thread message. It is filed once, as ``gate`` under the run's key; the thread
message's id is kept in the event's ``data``. A choice a run also routed to
the parent (an ask record with ``gate.target == "choice"``) is filed under
the choice's key.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from ..cflow2 import store as run_store
from ..plan import store as plan_store
from . import ctxsum_store

log = logging.getLogger(__name__)

KIND_THREAD = "thread"
KIND_THREAD_ASK = "thread_ask"
KIND_QA = "qa"
KIND_PLAN = "plan"
KIND_GATE = "gate"

USER = "user"
AGENT = "agent"
SESSION = "session"

#: Quote length: a person's text is quoted, an agent's is abridged to its
#: first line (plan decision d-quote of claunch-5cijd.2).
QUOTE_USER = 300
QUOTE_AGENT = 120
ANSWER_MAX = 300

#: First read of a session's threads: the newest messages only.
HEADING_MAX = 20
# ``selected.by`` values that are the driving agent's own pick: "window" is its
# held pick, released by the daemon when the option's interval passed.
SELF_PICKS = ("", AGENT, "unanswered", "self", "window")
THREAD_BACKFILL = 500
#: Journal events read per run slot and pass.
JOURNAL_TAIL = 600
RUN_ENDED = ("done", "aborted", "failed")   # cflow2 run statuses nothing follows
#: Events listed in one segment's summary prompt.
PROMPT_EVENTS = 30

_SPACE = re.compile(r"\s+")


# --------------------------------------------------------------------------- #
# text and time
# --------------------------------------------------------------------------- #
def to_epoch(value: Any) -> Optional[float]:
    """Epoch seconds of a store timestamp: a number, or ISO 8601 text (``Z``
    or an offset; none means UTC). ``None`` when it cannot be read."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


def one_line(text: Any, limit: int) -> str:
    """The whole text on one line, cut at ``limit`` characters."""
    flat = _SPACE.sub(" ", str(text or "")).strip()
    return flat if len(flat) <= limit else flat[:limit - 1].rstrip() + "…"


def first_line(text: Any, limit: int) -> str:
    """The first non-empty line, cut at ``limit`` characters. A line that is
    only a short label ending in a colon ("문제:") says nothing by itself, so
    the line after it is joined to it."""
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    if not lines:
        return ""
    head = lines[0]
    if len(lines) > 1 and len(head) <= HEADING_MAX and head.endswith((":", "：")):
        head = f"{head} {lines[1]}"
    return one_line(head, limit)


def quote_of(text: Any, author: str) -> str:
    """A person's text is quoted (:data:`QUOTE_USER` characters); anybody
    else's is abridged to its first line (:data:`QUOTE_AGENT`)."""
    if author == USER:
        return one_line(text, QUOTE_USER)
    return first_line(text, QUOTE_AGENT)


def _join(*parts: Any) -> str:
    return " — ".join(str(p).strip() for p in parts if p not in (None, "") and str(p).strip())


def _event(kind: str, key: str, **fields: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "kind": kind, "key": key, "ref": key, "container": "", "author": AGENT,
        "author_name": "", "ts": None, "ts_text": "", "title": "", "quote": "",
        "needs_answer": False, "status": "", "answer": "", "answered_by": "",
        "answered_by_name": "", "answered_at": None, "data": {},
    }
    out.update(fields)
    return out


# --------------------------------------------------------------------------- #
# gate keys (shared by the thread reader and the run reader)
# --------------------------------------------------------------------------- #
def gate_key(run_id: Any, *, ask: Any = None, instance: Any = None,
             choice: bool = False) -> str:
    """The key of a run's gate: the ask's id, or ``<run id>:<instance>`` for
    a choice (an ask id is unique across runs; an instance is not)."""
    if choice or not ask:
        return f"{run_id or ''}:{instance or ''}"
    return str(ask)


# --------------------------------------------------------------------------- #
# threads
# --------------------------------------------------------------------------- #
def _attachments(message: Dict[str, Any]) -> str:
    parts = []
    if message.get("images"):
        parts.append(f"[image ×{len(message['images'])}]")
    if message.get("files"):
        parts.append(f"[file ×{len(message['files'])}]")
    return " ".join(parts)


def _thread_gate_event(message: Dict[str, Any], gate: Dict[str, Any],
                       title: str) -> Dict[str, Any]:
    """A run's gate posted into a thread: filed as the gate it is."""
    data = message.get("data") or {}
    is_choice = gate.get("kind") == "choice" or not gate.get("ask")
    key = gate_key(gate.get("run"), ask=gate.get("ask"), instance=gate.get("instance"),
                   choice=is_choice)
    answer = data.get("answer") or {}
    answered = bool(answer.get("at"))
    return _event(
        KIND_GATE, key,
        ref=str(gate.get("ask") or gate.get("instance") or key),
        container=_join(gate.get("run"), gate.get("scope")).replace(" — ", "@"),
        author=AGENT, ts=to_epoch(gate.get("opened_at")) or to_epoch(message.get("at")),
        ts_text=str(message.get("at") or ""),
        title=str(gate.get("label") or ""),
        quote=first_line(gate.get("prompt") or message.get("body"), QUOTE_AGENT),
        needs_answer=True, status="answered" if answered else "open",
        answer=one_line(_join(answer.get("decision"), answer.get("text")), ANSWER_MAX)
        if answered else "",
        answered_by=USER if answered else "",
        answered_at=to_epoch(answer.get("at")) if answered else None,
        data={"run": gate.get("run"), "scope": gate.get("scope"),
              "gate": "choice" if is_choice else "ask",
              "instance": gate.get("instance"), "ask": gate.get("ask"),
              "child": gate.get("child"),
              "options": [o.get("name") for o in gate.get("options") or []],
              "thread": message.get("thread"), "thread_seq": message.get("seq"),
              "thread_message": message.get("id"), "thread_title": title},
    )


def thread_events(messages: Iterable[Dict[str, Any]],
                  titles: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
    """Events of one session's thread messages (``ThreadStore.scan`` rows).

    ``titles`` maps a thread id to its title. Daemon notices (``system``) and
    operator relays (``dispatch``) are not events."""
    titles = titles or {}
    out: List[Dict[str, Any]] = []
    for m in messages:
        kind, author = m.get("kind") or "message", m.get("author")
        if kind in ("system", "dispatch") or author == "system":
            continue
        tid = str(m.get("thread") or "")
        title = titles.get(tid, "")
        key = str(m.get("id") or f"seq:{m.get('seq')}")
        data = m.get("data") or {}
        if kind == "ask" and isinstance(data.get("gate"), dict):
            out.append(_thread_gate_event(m, data["gate"], title))
            continue
        who = {"user": USER, "agent": AGENT}.get(author, SESSION)
        base = {
            "ref": key, "container": tid, "author": who,
            "author_name": str(m.get("guest") or "") if who == SESSION else "",
            "ts": to_epoch(m.get("at")), "ts_text": str(m.get("at") or ""), "title": title,
            "quote": quote_of(m.get("body"), who) or _attachments(m),
        }
        extra = {"thread": tid, "seq": m.get("seq")}
        if m.get("reply_to"):
            extra["reply_to"] = m["reply_to"]
        if kind != "ask":
            out.append(_event(KIND_THREAD, key, data=extra, **base))
            continue
        answer, withdrawal = data.get("answer") or {}, data.get("withdrawal") or {}
        extra.update(type=data.get("type") or "text", choices=data.get("choices") or [])
        if answer.get("at"):
            state = {"status": "answered", "answered_by": USER,
                     "answered_at": to_epoch(answer.get("at")),
                     "answer": one_line(_join(answer.get("decision"), answer.get("text")),
                                        ANSWER_MAX)}
        elif withdrawal:
            extra["withdrawal"] = withdrawal.get("kind")
            state = {"status": "withdrawn", "answered_by": USER,
                     "answered_at": to_epoch(withdrawal.get("at")),
                     "answer": one_line(_join(f"[{withdrawal.get('kind')}]",
                                              withdrawal.get("text")), ANSWER_MAX)}
        else:
            state = {"status": "open"}
        out.append(_event(KIND_THREAD_ASK, key, needs_answer=True, data=extra,
                          **base, **state))
    return out


# --------------------------------------------------------------------------- #
# QA
# --------------------------------------------------------------------------- #
def qa_events(questions: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Events of one session's QA questions (``QaStore.list`` rows)."""
    out: List[Dict[str, Any]] = []
    for q in questions:
        answer = q.get("answer") or None
        status = str(q.get("status") or "open")
        fields: Dict[str, Any] = {"status": status}
        if answer:
            fields.update(
                answer=one_line(_join(", ".join(answer.get("choices") or []),
                                      answer.get("text")), ANSWER_MAX),
                answered_by=USER, answered_at=to_epoch(answer.get("at")))
        out.append(_event(
            KIND_QA, str(q["id"]), author=AGENT,
            ts=to_epoch(q.get("created_at")), ts_text=str(q.get("created_at") or ""),
            title=one_line(q.get("title"), QUOTE_USER),
            quote=first_line(q.get("title"), QUOTE_AGENT), needs_answer=True,
            data={"options": [o.get("label") for o in q.get("options") or []],
                  "revision": q.get("revision"), "thread": q.get("thread"),
                  "rediscuss": bool((answer or {}).get("rediscuss"))},
            **fields))
    return out


# --------------------------------------------------------------------------- #
# plan
# --------------------------------------------------------------------------- #
def plan_events(plan: Optional[Dict[str, Any]], *, sealed: bool = False) -> List[Dict[str, Any]]:
    """Events of one plan document's decision nodes (``PlanStore.get`` or
    ``get_round``).

    A decision under an option that was not taken, with no result, is not an
    event: nobody is asked it. A decision carries no creation time: an answered one is stamped with its
    answer's time and an unanswered one with the plan's last write, and the
    ledger keeps whichever it filed first. An unanswered decision of a sealed
    round can no longer be answered and is filed ``closed``."""
    if not plan:
        return []
    round_key = plan_store.round_key(plan.get("run"), plan.get("round"))
    written = plan.get("updated_at") or plan.get("created_at")
    out: List[Dict[str, Any]] = []
    live = {n["id"] for n in plan_store.walk_active(plan.get("steps") or [])}
    for node in plan_store.walk(plan.get("steps") or []):
        if node.get("kind") != "decision":
            continue
        result = node.get("result") or None
        if not result and node["id"] not in live:
            continue   # under an option that is not the path taken: nobody is asked
        fields: Dict[str, Any] = {"status": "closed" if sealed else "open"}
        stamp = written
        if result and result.get("choice"):
            by = USER if result.get("by") == USER else AGENT
            fields = {"status": "answered", "answered_by": by,
                      "answered_at": to_epoch(result.get("at")),
                      "answer": one_line(_join(result.get("choice"), result.get("note")),
                                         ANSWER_MAX)}
            stamp = result.get("at") or written
        options = node.get("options") or []
        out.append(_event(
            KIND_PLAN, f"{round_key}/{node['id']}", ref=str(node["id"]),
            container=round_key, author=AGENT, ts=to_epoch(stamp), ts_text=str(stamp or ""),
            title=one_line(plan.get("title"), QUOTE_AGENT),
            quote=first_line(node.get("title"), QUOTE_AGENT), needs_answer=True,
            data={"options": [o.get("label") for o in options if not o.get("rejected")],
                  "recommended": next((o.get("label") for o in options
                                       if o.get("recommended") or o.get("default")), None),
                  "rev": node.get("rev"), "sealed": bool(sealed),
                  "rediscussed": bool(node.get("rediscussed"))},
            **fields))
    return out


# --------------------------------------------------------------------------- #
# cflow2 gates
# --------------------------------------------------------------------------- #
def _answerer(by: Any, state: Dict[str, Any], session: str,
              asked: Sequence[Dict[str, Any]] = ()) -> Tuple[str, str]:
    """``(author, name)`` of whoever answered a gate."""
    by = str(by or "")
    if by == USER:
        return USER, ""
    if by == "parent":
        return SESSION, str(state.get("driver_parent") or "")
    if by in SELF_PICKS or by in (session, str(state.get("driver") or "")):
        return AGENT, ""
    for entry in asked:
        if by in (entry.get("handle"), entry.get("session")):
            return SESSION, str(entry.get("session") or by)
    return SESSION, by


def gate_events(state: Optional[Dict[str, Any]], journal: Iterable[Dict[str, Any]],
                *, session: str, scope: str = "", prompts: Optional[Dict[str, str]] = None,
                all_choices: bool = False) -> List[Dict[str, Any]]:
    """Events of one run slot: its ask records (``state["asks"]``) and the
    choices of its journal.

    Every ask is an event. A choice is one when a person may take it (its
    chooser is not the agent alone) or somebody other than the agent took it;
    ``all_choices`` files the agent's own choices too. ``prompts`` maps a
    choice's instance to its rendered prompt, when the caller read one."""
    state = state or {}
    prompts = prompts or {}
    run_id = state.get("run_id") or ""
    container = f"{run_id}@{scope}" if scope else str(run_id)
    out: Dict[str, Dict[str, Any]] = {}

    def base(extra: Dict[str, Any]) -> Dict[str, Any]:
        return {"run": run_id, "scope": scope, "workflow": state.get("workflow"), **extra}

    # choices, from the journal
    choices: Dict[str, Dict[str, Any]] = {}
    for ev in journal:
        name, iid = ev.get("event"), str(ev.get("instance") or "")
        if not iid:
            continue
        if name == "waiting" and ev.get("kind") == "choose":
            choices[iid] = {"node": ev.get("node"), "chooser": ev.get("chooser") or AGENT,
                            "opened": ev.get("ts"), "selected": None, "left": None}
        elif name == "left" and iid in choices:
            choices[iid]["left"] = ev
        elif name == "selected" and not ev.get("kind") and ev.get("option") is not None:
            entry = choices.setdefault(iid, {"node": ev.get("node"), "chooser": "",
                                             "opened": ev.get("ts"), "selected": None,
                                             "left": None})
            entry["selected"] = ev
    for iid, entry in choices.items():
        picked = entry["selected"]
        person = entry["chooser"] not in ("", AGENT) or (
            picked is not None and _answerer(picked.get("by"), state, session)[0] != AGENT)
        if not (person or all_choices):
            continue
        fields: Dict[str, Any] = {"status": "open"}
        left = entry.get("left")
        if picked is None and left is not None:
            # the run left the choice with nobody choosing (a parallel branch
            # settled first): no answer can come any more
            fields = {"status": "closed", "answered_at": to_epoch(left.get("ts"))}
        if picked is not None:
            who, name = _answerer(picked.get("by"), state, session)
            fields = {"status": "answered", "answered_by": who, "answered_by_name": name,
                      "answered_at": to_epoch(picked.get("ts")),
                      "answer": one_line(_join(picked.get("option"), picked.get("reason")),
                                         ANSWER_MAX)}
        label = str(entry.get("node") or iid).rsplit("/", 1)[-1]
        key = gate_key(run_id, instance=iid, choice=True)
        out[key] = _event(
            KIND_GATE, key, ref=iid, container=container, author=AGENT,
            ts=to_epoch(entry.get("opened")), ts_text=str(entry.get("opened") or ""),
            title=label, quote=first_line(prompts.get(iid), QUOTE_AGENT) or label,
            needs_answer=True,
            data=base({"gate": "choice", "instance": iid, "node": entry.get("node"),
                       "chooser": entry.get("chooser"),
                       **({"left": left.get("outcome"), "why": left.get("why")}
                          if picked is None and left is not None else {})}),
            **fields)

    # asks, from the state
    for rec in (state.get("asks") or {}).values():
        gate = rec.get("gate") or {}
        answer = rec.get("answer") or {}
        status = str(rec.get("status") or "open")
        fields = {"status": status if status in ("open", "answered") else "closed"}
        if status == "answered":
            who, name = _answerer(answer.get("by"), state, session, rec.get("asked") or ())
            fields.update(
                answered_by=who, answered_by_name=name, answered_at=to_epoch(rec.get("closed")),
                answer=one_line(_join(answer.get("decision"), answer.get("reason")), ANSWER_MAX))
        extra = base({"gate": "ask", "ask": rec.get("id"), "instance": rec.get("instance"),
                      "node": rec.get("node"), "ask_kind": rec.get("kind"),
                      "options": [o.get("name") for o in rec.get("options") or []],
                      "asked": [e.get("handle") or e.get("session")
                                for e in rec.get("asked") or []]})
        if gate.get("target") == "choice":
            # the same choice, also routed to the parent: one event, the choice's
            key = gate_key(run_id, instance=gate.get("instance") or rec.get("instance"),
                           choice=True)
            old = out.get(key)
            if old is not None:
                old["data"]["ask"] = rec.get("id")
                if old["quote"] == old["title"]:
                    old["quote"] = first_line(rec.get("prompt"), QUOTE_AGENT) or old["quote"]
                if old["status"] == "open" and fields["status"] == "answered":
                    old.update(fields)
                continue
            extra["gate"] = "choice"
            ref = str(gate.get("instance") or rec.get("instance") or rec.get("id"))
        else:
            key = gate_key(run_id, ask=rec.get("id"))
            ref = str(rec.get("id"))
        out[key] = _event(
            KIND_GATE, key, ref=ref, container=container, author=AGENT,
            ts=to_epoch(rec.get("opened_at")) or to_epoch(rec.get("opened")),
            ts_text=str(rec.get("opened") or ""), title=str(rec.get("label") or ""),
            quote=first_line(rec.get("prompt"), QUOTE_AGENT), needs_answer=True,
            data=extra, **fields)
    return sorted(out.values(), key=lambda e: (e["ts"] or 0.0, e["key"]))


# --------------------------------------------------------------------------- #
# segments
# --------------------------------------------------------------------------- #
def segment_span(segment: Dict[str, Any]) -> Tuple[float, float]:
    """A segment's ``(start, end)`` in epoch seconds: its transcript
    timestamps, or the ledger's own clock where a record carried none."""
    start = to_epoch(segment.get("ts_start"))
    end = to_epoch(segment.get("ts_end"))
    if start is None:
        start = float(segment.get("opened_at") or 0.0)
    if end is None:
        end = float(segment.get("touched_at") or start)
    return start, max(start, end)


def segment_for(ts: float, segments: Sequence[Dict[str, Any]], *,
                final: bool = False) -> Optional[int]:
    """The segment an event at ``ts`` belongs to: the first one (by ordinal)
    whose end is not before ``ts`` -- the conversation that was going on at
    that moment, or the one that followed it. ``None`` while no segment
    reaches ``ts`` yet; with ``final`` (the session has ended) the last
    segment takes what is left."""
    last = None
    for segment in segments:
        last = segment
        if segment_span(segment)[1] >= ts:
            return int(segment["id"])
    if final and last is not None:
        return int(last["id"])
    return None


def prompt_lines(events: Sequence[Dict[str, Any]], limit: int = PROMPT_EVENTS) -> List[str]:
    """One line per event for a segment's summary prompt: id, kind, who and
    the quote (and the answer, when there is one)."""
    lines = []
    for e in list(events)[-limit:]:
        who = e.get("author_name") or e.get("author") or ""
        line = f"- {e.get('ref') or e.get('key')} [{e.get('kind')}, {who}] {e.get('quote') or ''}"
        if e.get("needs_answer"):
            if e.get("answer"):
                by = e.get("answered_by_name") or e.get("answered_by") or ""
                line += f" → 답({by}): {e['answer']}"
            elif e.get("status") in ctxsum_store.UNANSWERED:
                line += " → 미응답"
        lines.append(line.rstrip())
    return lines


# --------------------------------------------------------------------------- #
# the collector
# --------------------------------------------------------------------------- #
def run_slots(name: str, sdef: Any) -> List[Tuple[str, str]]:
    """``(cwd, scope)`` of every cflow2 run slot the session drives in its
    working directory: its main run, side runs and nested runs."""
    cwd = str(getattr(sdef, "cwd", "") or "")
    if not cwd:
        return []
    out = []
    for scope in run_store.list_scopes(cwd):
        try:
            mine = run_store.session_of(scope) == name and run_store.is_own(scope)
        except run_store.StoreError:
            mine = False
        if mine:
            out.append((cwd, scope))
    return out


class Collector:
    """Reads a session's events from the stores and files them.

    ``threads``, ``qa`` and ``plans`` are the daemon's stores (or callables
    returning them, read at each pass); a missing one is skipped. ``slots``
    lists a session's run slots (:func:`run_slots`)."""

    def __init__(self, *, threads: Any = None, qa: Any = None, plans: Any = None,
                 slots: Callable[[str, Any], List[Tuple[str, str]]] = run_slots,
                 all_choices: bool = False) -> None:
        self._threads, self._qa, self._plans = threads, qa, plans
        self._slots = slots
        self.all_choices = all_choices
        self._prompts_memo: Tuple[Any, Dict[str, str]] = (None, {})

    @staticmethod
    def _store(value: Any) -> Any:
        return value() if callable(value) else value

    # readers ------------------------------------------------------------ #
    def _read_threads(self, name: str, ledger: ctxsum_store.Ledger,
                      now: float) -> List[Dict[str, Any]]:
        threads = self._store(self._threads)
        if threads is None:
            return []
        position = ledger.event_cursor(name, KIND_THREAD)
        if position:
            messages = threads.scan(name, after=int(position))
        else:
            messages = list(reversed(threads.scan(name, newest=True, limit=THREAD_BACKFILL)))
        # asks filed open may have been answered since: read those rows again
        seen = {m.get("seq") for m in messages}
        gone: List[Dict[str, Any]] = []
        waiting = ledger.unanswered_events(name, (KIND_THREAD_ASK, KIND_GATE))
        for row in waiting:
            data = row.get("data") or {}
            tid = data.get("thread")
            seq = data.get("seq") if row["kind"] == KIND_THREAD_ASK else data.get("thread_seq")
            if not tid or seq is None or seq in seen:
                continue
            try:
                message = threads.entry(str(tid), int(seq))
            except Exception:
                message = None
            if message is not None:
                messages.append(message)
            elif row["kind"] == KIND_THREAD_ASK:
                gone.append(_gone(row))   # the thread was deleted
        titles: Dict[str, str] = {}
        for tid in {str(m.get("thread") or "") for m in messages}:
            try:
                titles[tid] = str(threads.get(tid).get("title") or "")
            except Exception:
                titles[tid] = ""
        if messages:
            top = max(int(m.get("seq") or 0) for m in messages)
            if top > int(position or 0):
                ledger.set_event_cursor(name, KIND_THREAD, top, now)
        return thread_events(messages, titles) + gone

    def _read_qa(self, name: str, ledger: ctxsum_store.Ledger) -> List[Dict[str, Any]]:
        qa = self._store(self._qa)
        if qa is None:
            return []
        out = qa_events(qa.list(name).get("questions") or [])
        listed = {e["key"] for e in out}
        # a question the session deleted is no longer waiting on anybody
        out.extend(_gone(row) for row in ledger.unanswered_events(name, (KIND_QA,))
                   if row["key"] not in listed)
        return out

    def _read_plans(self, name: str, ledger: ctxsum_store.Ledger,
                    now: float) -> List[Dict[str, Any]]:
        plans = self._store(self._plans)
        if plans is None:
            return []
        out: List[Dict[str, Any]] = []
        rounds = plans.rounds(name).get("rounds") or []
        done = int(ledger.event_cursor(name, KIND_PLAN) or 0)
        for row in rounds[done:]:
            out.extend(plan_events(plans.get_round(name, row["key"]), sealed=True))
        if len(rounds) != done:
            ledger.set_event_cursor(name, KIND_PLAN, len(rounds), now)
        out.extend(plan_events(plans.get(name)))
        return out

    def _read_gates(self, name: str, sdef: Any,
                    ledger: ctxsum_store.Ledger) -> List[Dict[str, Any]]:
        """Gates of every run slot the session drives, plus the filed gates
        that can no longer be answered, as ``closed``:

        * an open gate of a run whose status is terminal (``RUN_ENDED``);
        * an unanswered ledger row whose run is in none of the slots read
          (the slot was archived, or a new run replaced it).

        The second rule is applied only when every slot was read: a slot that
        failed to load says nothing about the rows of its run. Rows read from
        a child's run through a thread (``data.child``) are left to the
        thread reader."""
        out: List[Dict[str, Any]] = []
        runs: set = set()
        complete = True
        for cwd, scope in self._slots(name, sdef):
            try:
                st = run_store.RunStore(cwd, scope)
                state = st.load_state()
                journal = st.journal_tail(JOURNAL_TAIL)
            except Exception as exc:   # a run file mid-write, an archived slot
                log.debug("ctxsum events: run %s/%s unreadable: %s", cwd, scope, exc)
                complete = False
                continue
            events = gate_events(state, journal, session=name, scope=scope,
                                 prompts=self._choice_prompts(cwd, scope, state),
                                 all_choices=self.all_choices)
            status = state.get("status")
            if status in RUN_ENDED:
                for event in events:
                    if (event.get("needs_answer")
                            and event.get("status") in ctxsum_store.UNANSWERED):
                        event["status"] = "closed"
                        event["data"] = {**(event.get("data") or {}), "run_status": status}
            runs.add(str(state.get("run_id") or ""))
            out.extend(events)
        if complete:
            for row in ledger.unanswered_events(name, (KIND_GATE,)):
                data = row.get("data") or {}
                run = str(data.get("run") or "")
                if data.get("child") or not run or run in runs:
                    continue
                out.append(_gone(row))
        return out

    def _choice_prompts(self, cwd: str, scope: str, state: Dict[str, Any]) -> Dict[str, str]:
        """Rendered prompts of the run's open choices a person may take. Read
        only while a choice is open, and once per set of open choices: it
        loads the run's chart."""
        waiting = frozenset(
            iid for iid, inst in (state.get("inst") or {}).items()
            if (inst or {}).get("await") == "choose")
        if state.get("status") not in ("running", "waiting_approval") or not waiting:
            return {}
        memo = (cwd, scope, state.get("run_id"), waiting)
        if self._prompts_memo[0] == memo:
            return self._prompts_memo[1]
        try:
            from ..cflow2 import runtime
            payload = runtime.status(cwd=cwd, scope=scope, tick=False)
        except Exception:
            return {}
        prompts = {str(c.get("instance")): str(c.get("prompt") or "")
                   for c in payload.get("choices") or []
                   if c.get("chooser") != AGENT and c.get("instance")}
        self._prompts_memo = (memo, prompts)
        return prompts

    # one pass ----------------------------------------------------------- #
    def collect(self, name: str, sdef: Any, ledger: ctxsum_store.Ledger, *,
                final: bool = False, now: Optional[float] = None) -> Dict[str, Any]:
        """Read every source once, file what is new or changed, and attach
        the events a segment now reaches. A source that fails is skipped and
        named in ``errors``; the others are still read."""
        now = time.time() if now is None else now
        result: Dict[str, Any] = {"new": 0, "updated": 0, "attached": 0, "errors": {}}
        readers = (
            (KIND_THREAD, lambda: self._read_threads(name, ledger, now)),
            (KIND_QA, lambda: self._read_qa(name, ledger)),
            (KIND_PLAN, lambda: self._read_plans(name, ledger, now)),
            (KIND_GATE, lambda: self._read_gates(name, sdef, ledger)),
        )
        found: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for source, read in readers:
            try:
                for event in read():
                    old = found.get((event["kind"], event["key"]))
                    found[(event["kind"], event["key"])] = _merge(old, event)
            except Exception as exc:
                log.exception("ctxsum events: reading %s of %r failed", source, name)
                result["errors"][source] = str(exc)[:200]
        for event in found.values():
            if event.get("ts") is None:
                event["ts"] = now
            if event["kind"] == KIND_GATE:
                _keep_thread_side(event, ledger.event(name, KIND_GATE, event["key"]))
            how = ledger.upsert_event(name, event, now=now)
            if how in result:
                result[how] += 1
        result["attached"] = attach(name, ledger, final=final, now=now)
        return result


def _merge(old: Optional[Dict[str, Any]], new: Dict[str, Any]) -> Dict[str, Any]:
    """One gate read from two stores (the run and a thread it was posted
    into): the run's record stands, the thread's ids are added to it, and an
    answer either side holds is kept."""
    if old is None:
        return new
    run, thread = (new, old) if "thread" in (old.get("data") or {}) else (old, new)
    merged = dict(run)
    merged["data"] = {**(thread.get("data") or {}), **(run.get("data") or {})}
    if run.get("status") != "answered" and thread.get("status") == "answered":
        for key in ("status", "answer", "answered_by", "answered_by_name", "answered_at"):
            merged[key] = thread.get(key)
    if merged.get("quote") == merged.get("title") and thread.get("quote"):
        merged["quote"] = thread["quote"]
    return merged


def _gone(row: Dict[str, Any]) -> Dict[str, Any]:
    """A filed question whose source record no longer exists: the same event,
    ``closed``."""
    event = {k: row.get(k) for k in _event("", "")}
    event["status"] = "closed"
    event["data"] = {**(row.get("data") or {}), "gone": True}
    return event


def _keep_thread_side(event: Dict[str, Any], old: Optional[Dict[str, Any]]) -> None:
    """A gate that was posted into a thread is read from the thread once and
    from its run at every pass: the later reads keep what the thread gave
    (its ids, the prompt snapshot)."""
    if old is None:
        return
    kept = {k: v for k, v in (old.get("data") or {}).items()
            if k.startswith("thread") or k == "child"}
    event["data"] = {**kept, **(event.get("data") or {})}
    if event.get("quote") == event.get("title") and old.get("quote"):
        event["quote"] = old["quote"]
    if event.get("status") != "answered" and old.get("status") == "answered":
        # answered in the thread (a child's gate): the run slot read here is another's
        for key in ("status", "answer", "answered_by", "answered_by_name", "answered_at"):
            event[key] = old.get(key)


def attach(name: str, ledger: ctxsum_store.Ledger, *, final: bool = False,
           now: Optional[float] = None) -> int:
    """Give every event without a segment the one its time falls in
    (:func:`segment_for`). Returns how many were attached."""
    now = time.time() if now is None else now
    pending = ledger.unattached_events(name)
    if not pending:
        return 0
    segments = ledger.segments(name)
    count = 0
    for event in pending:
        segment_id = segment_for(float(event["ts"]), segments, final=final)
        if segment_id is not None:
            ledger.attach_event(event["id"], segment_id, now)
            count += 1
    return count
