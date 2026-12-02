"""Context summaries: a session's conversation, summarized as it grows
(claunch-5cijd.1), with the structured events around it quoted by id
(claunch-5cijd.2, :mod:`ctxsum_events`).

Input is the chat mode's message list (:mod:`chat_stream`): what a person
typed, what claunch delivered, and what the agent answered. Nothing here
reads the observer or the operators.

Three levels, each built from the one below:

1. **Exchange** -- one input (a person's message, a delivery, or several in a
   row) and the agent turn that answered it. Only its digest is kept: the
   opening text, the agent's text blocks and a count of tool calls per name.
2. **Segment** -- consecutive exchanges on one subject. A segment is
   summarized once, when it closes.
3. **Session summary** -- the previous cumulative summary plus the segment
   summary that just arrived, rewritten as one.

When a segment closes is decided at each turn's end (the daemon's ``busy`` ->
``idle`` status edge, the same signal :mod:`qa_nudge` uses):

- the caps always apply: digest characters, exchange count, age since the
  segment opened, and idle time since its last exchange;
- below the caps, Jev (:mod:`jev`) is asked one Choice about the exchange that
  just ended: keep collecting, close the segment, or record nothing;
- with no Jev key or a failed call the caps alone close segments.

Summaries are written by the daemon's ``llm:`` backend (:mod:`briefing`), two
calls per closed segment, metered under the ``ctxsum`` feature.

Everything is stored in the ledger (:mod:`ctxsum_store`); ``docs/context-
summary.md`` describes it. The feature is off by default (``daemon.ctxsum``);
the manual refresh route works while it is off.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from aiohttp import web

from .. import store
from . import (briefing, chat_stream, ctxsum_events, ctxsum_store, ctxsum_tree, jev,
               periodic_stats, refgraph, transcript_view)
from .harness import CLAUDE_HARNESS
from .session import STATUS_BUSY, STATUS_EXITED, STATUS_IDLE

log = logging.getLogger(__name__)

FEATURE = "ctxsum"
POLL = 5.0
#: The name the tree pass runs under in the clock's running set.
TREE_JOB = "__tree__"
#: Seconds a session must have read idle before its turn counts as ended.
SETTLE = 5.0
#: Summary format version, stored on every summary row. Raise it when the
#: prompts or the fields change.
FORMAT = 2   # 2: the segment answer carries "relations" (claunch-5cijd.15)
#: Transcript records read from the tail the first time a session is seen
#: (and after its transcript file changes).
BACKFILL_RECORDS = 300
#: Events a session view carries (the newest); the events route pages the rest.
EVENTS_IN_VIEW = 200
#: How much of the opening task's first line a delivery must contain to be
#: read as the one that carried it, and how much of the task an exchange keeps.
TASK_HEAD_CHARS = 80
TASK_MAX_CHARS = 6000

BOUNDARIES = ("before", "after", "both")
#: Summary lengths (``ctxsum_summary_length``): characters of a segment
#: summary and progress items kept in a session summary.
LENGTHS: Dict[str, Dict[str, int]] = {
    "short": {"summary": 200, "progress": 5},
    "default": {"summary": 400, "progress": 8},
    "long": {"summary": 800, "progress": 12},
}

#: Which sessions the clock summarizes (``ctxsum_scope``): every session, the
#: ones named in ``ctxsum_scope_sessions``, or the ones a person has written
#: to (an exchange whose opener is ``user``).
SCOPE_ALL, SCOPE_LISTED, SCOPE_USER = "all", "listed", "user_origin"
SCOPES = (SCOPE_ALL, SCOPE_LISTED, SCOPE_USER)

#: Where the clock's first read of a session starts (``ctxsum_backfill``,
#: claunch-5cijd.8): ``none`` reads only what was written after the feature
#: was turned on, ``tail`` the last :data:`BACKFILL_RECORDS` records (what
#: every first read did before). A session that already has a cursor
#: continues from it whatever this says.
BACKFILL_NONE, BACKFILL_TAIL = "none", "tail"
BACKFILLS = (BACKFILL_NONE, BACKFILL_TAIL)
#: ``tree_state`` key: when the feature was turned on. ``PUT /api/ctxsum``
#: writes it when it turns the feature on and drops it when it turns it off;
#: a feature turned on by ``claunch daemon config`` gets it at the first read
#: that needs it (:meth:`Summarizer._ingest`).
ENABLED_AT_KEY = "enabled_at"
#: Which exchanges get a Jev segment judgment (``ctxsum_jev_openers``): the
#: ones a person opened (typed, or delivered from a person's channel), only
#: the typed ones, or every exchange.
OPENERS_PERSON, OPENERS_USER, OPENERS_ALL = "person", "user", "all"
JEV_OPENERS = (OPENERS_PERSON, OPENERS_USER, OPENERS_ALL)
#: Delivery families a person writes through (``chat_stream`` origin
#: families). The opening task a person gave makes its exchange's opener
#: ``user``; the one a parent session gave is a machine delivery.
PERSON_FAMILIES = ("thread", "qa", "plan")
#: Seconds between two looks for summaries the budget deferred, and how many
#: sessions one look catches up.
DEFERRED_POLL = 60.0
DEFERRED_PER_PASS = 2

ACTION_CONTINUE = "continue"
ACTION_CLOSE_BEFORE = "close_before"
ACTION_CLOSE_AFTER = "close_after"
ACTION_NOTHING = "nothing"


# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #
def policy(cfg: Dict[str, Any]) -> Dict[str, Any]:
    def num(key: str, default: float) -> float:
        try:
            return float(cfg.get(key))
        except (TypeError, ValueError):
            return default
    boundary = str(cfg.get("ctxsum_jev_boundary") or "before")
    length = str(cfg.get("ctxsum_summary_length") or "default")
    scope = str(cfg.get("ctxsum_scope") or SCOPE_ALL)
    openers = str(cfg.get("ctxsum_jev_openers") or OPENERS_PERSON)
    backfill = str(cfg.get("ctxsum_backfill") or BACKFILL_NONE)
    listed = cfg.get("ctxsum_scope_sessions")
    if isinstance(listed, str):                 # `claunch daemon config set` writes "a,b"
        listed = listed.split(",")
    elif not isinstance(listed, (list, tuple)):
        listed = ()
    return {
        "enabled": bool(cfg.get("ctxsum")),
        "segment_max_chars": int(num("ctxsum_segment_max_chars", 20000)),
        "segment_max_exchanges": int(num("ctxsum_segment_max_exchanges", 12)),
        "segment_max_age": num("ctxsum_segment_max_age", 7200.0),
        "segment_idle": num("ctxsum_segment_idle", 300.0),
        "segment_idle_min_chars": int(num("ctxsum_segment_idle_min_chars", 3000)),
        "exchange_max_chars": int(num("ctxsum_exchange_max_chars", 4000)),
        "jev_min_confidence": num("ctxsum_jev_min_confidence", 0.6),
        "jev_max_chars": int(num("ctxsum_jev_max_chars", 8000)),
        "jev_boundary": boundary if boundary in BOUNDARIES else "before",
        "summary_length": length if length in LENGTHS else "default",
        "scope": scope if scope in SCOPES else SCOPE_ALL,
        "scope_sessions": sorted({str(n).strip() for n in listed if str(n).strip()}),
        "jev_openers": openers if openers in JEV_OPENERS else OPENERS_PERSON,
        "backfill": backfill if backfill in BACKFILLS else BACKFILL_NONE,
        "llm_preset": str(cfg.get("ctxsum_llm_preset") or "").strip(),
        **ctxsum_store.budget_policy(cfg),
        "llm_timeout": ctxsum_store.llm_timeout(cfg),
    }


def jev_wanted(exchange: Dict[str, Any], openers: str) -> bool:
    """Whether ``exchange`` gets a Jev segment judgment under the
    ``ctxsum_jev_openers`` value. An exchange only machines opened (mesh,
    cflow, notice, the harness) is filed without one."""
    if openers == OPENERS_ALL:
        return True
    if exchange.get("opener") == "user":
        return True
    if openers == OPENERS_USER:
        return False
    families = exchange.get("families") or [exchange.get("family") or ""]
    return exchange.get("opener") == "delivery" and any(
        f in PERSON_FAMILIES for f in families)


#: Defined beside the bundle call, which this module's import of
#: :mod:`ctxsum_tree` keeps from importing back.
llm_preset = ctxsum_tree.llm_preset
llm_for = ctxsum_tree.llm_for


#: The prompt cache state of a summary backend, as docs/context-summary.md
#: 「요청 구성과 프롬프트 캐시」 records it (claunch-5cijd.8): ``measured``
#: (automatic prefix cache, hits measured), ``no_marker`` (Anthropic: caches
#: only what a ``cache_control`` mark names, and these calls send none) and
#: ``unknown``. Measured providers are listed by name; a new measurement adds
#: one here and a row to that table.
CACHE_MEASURED_PROVIDERS = frozenset({"opengateway"})
CACHE_MEASURED, CACHE_NO_MARKER, CACHE_UNKNOWN = "measured", "no_marker", "unknown"


def cache_state(provider: str, endpoint: str = "", model: str = "") -> str:
    """Which of the three cache states a backend is in (:data:`CACHE_MEASURED`
    and the rest), from its provider name, endpoint and model. A measured
    provider's name in the endpoint counts as that provider."""
    provider = str(provider or "").strip().lower()
    where = f"{provider} {endpoint or ''}".lower()
    if "anthropic" in where or str(model or "").lower().startswith("claude"):
        return CACHE_NO_MARKER
    # a preset typed by hand names no provider: its endpoint's host does
    if provider in CACHE_MEASURED_PROVIDERS or any(
            name in str(endpoint or "").lower() for name in CACHE_MEASURED_PROVIDERS):
        return CACHE_MEASURED
    return CACHE_UNKNOWN


def settings_view() -> Dict[str, Any]:
    cfg = store.daemon_config()
    key, source = jev.resolve_key(cfg)
    doc = store.load()
    wanted = llm_preset(cfg)
    llm = llm_for(cfg, doc)
    presets = [{"id": row["id"], "profile": row["profile"],
                "provider": row["resolved"]["provider"],
                "model": row["resolved"]["model"],
                "usable": bool(row["resolved"]["endpoint"] and row["resolved"]["model"]
                               and row["resolved"]["has_key"]),
                "cache": cache_state(row["resolved"]["provider"], row["resolved"]["endpoint"],
                                     row["resolved"]["model"]),
                "error": row["error"]}
               for row in briefing.presets_for_display(doc)]
    return {
        **policy(cfg),
        "tree": ctxsum_tree.policy(cfg),
        "jev_model": jev.model_for(cfg, FEATURE),
        "jev_model_pin": str(cfg.get("jev_model_" + FEATURE) or ""),
        "jev_key_set": bool(key),
        "jev_key_source": source,
        "llm_configured": briefing.llm_configured(llm),
        "llm_model": str(llm.get("model") or ""),
        # claunch-5cijd.8: which backend the summary calls use. llm_preset is
        # the setting ("" follows briefing); llm_resolved_preset is the preset
        # that serves now ("" is the briefing block's own fields).
        "llm_preset": wanted,
        "llm_preset_missing": bool(wanted) and llm.get("preset") != wanted,
        "llm_resolved_preset": str(llm.get("preset") or ""),
        "llm_provider": str(llm.get("provider") or ""),
        "llm_profile": str(llm.get("profile") or ""),
        "llm_presets": presets,
        "llm_cache": cache_state(str(llm.get("provider") or ""),
                                 str(llm.get("endpoint") or ""), str(llm.get("model") or "")),
        "format": FORMAT,
    }


# --------------------------------------------------------------------------- #
# exchanges, from chat messages
# --------------------------------------------------------------------------- #
def clip(text: str, max_chars: int) -> str:
    """``text`` cut to ``max_chars``: a third from the head, the rest from the
    tail, with a marker saying how much is gone."""
    text = (text or "").strip()
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head = max_chars // 3
    tail = max_chars - head
    return (text[:head] + f"\n[... {len(text) - max_chars} characters omitted ...]\n"
            + text[len(text) - tail:])


def _opening_text(msg: Dict[str, Any]) -> str:
    parts: List[str] = []
    for block in msg.get("blocks") or ():
        text = str(block.get("text") or "")
        if block.get("type") == "pasted":
            parts.append(f"[pasted, {block.get('lines') or 0} lines] {text[:200]}")
        elif text.strip():
            parts.append(text.strip())
    return "\n".join(parts)


_OPENER_RANK = {"none": 0, "harness": 1, "delivery": 2, "user": 3}


def _new_exchange(msg: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "seq_start": int(msg.get("seq", -1)), "seq_end": int(msg.get("last_seq", -1)),
        "ts_start": str(msg.get("ts") or ""), "ts_end": str(msg.get("ts") or ""),
        "opener": "none", "family": "", "families": [], "senders": [], "task": False,
        "opening": [], "agent_texts": [], "tools": {}, "has_agent": False,
    }


def _task_head(task: str) -> str:
    """The start of the opening task's first line: what a delivery must hold
    to be the one that carried the task."""
    for line in (task or "").splitlines():
        if line.strip():
            return line.strip()[:TASK_HEAD_CHARS]
    return ""


def build_exchanges(messages: Sequence[Dict[str, Any]], *,
                    skip_leading: bool = False, opening_task: str = "",
                    task_from: str = "user") -> List[Dict[str, Any]]:
    """Chat messages (oldest first) as exchanges.

    A ``user`` or ``system`` message opens an exchange; several in a row are
    one opening. The ``assistant`` messages up to the next opening belong to
    it. Sidechain messages (sub-agents) are left out. ``skip_leading`` drops
    assistant messages that come before the first opening, for a read that
    starts in the middle of a turn.

    ``opening_task`` is the session's recorded task (``SessionDef.task``) and
    ``task_from`` who gave it (``user``, or the parent session). The opening
    delivery carries that task after tens of thousands of characters of
    prompt packs and briefings, so its clipped body would hold none of it:
    the first delivery that contains the task is written as the task instead,
    and when a person gave it the exchange's opener is ``user``.
    """
    out: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    task = (opening_task or "").strip()
    task_head = _task_head(task)
    for msg in messages:
        if msg.get("sidechain"):
            continue
        role = msg.get("role")
        if role in ("user", "system"):
            if cur is None or cur["has_agent"]:
                cur = _new_exchange(msg)
                out.append(cur)
            origin = msg.get("origin") or {}
            if role == "user":
                kind, line = "user", "[user] " + _opening_text(msg)
            elif (task_head and origin.get("source") == "claunch"
                  and task_head in _opening_text(msg)):
                task_head = ""                      # once per read
                who = str(task_from or "user")
                kind = "user" if who == "user" else "delivery"
                line = f"[opening task from {who}] " + clip(task, TASK_MAX_CHARS)
                cur["task"] = True
                cur["family"] = cur["family"] or "task"
                if who not in cur["senders"]:
                    cur["senders"].append(who)
            elif origin.get("source") == "claunch":
                kind = "delivery"
                senders = [str(s) for s in origin.get("senders") or ()]
                who = f" from {', '.join(senders)}" if senders else ""
                line = (f"[{origin.get('family') or 'notice'}{who}] "
                        f"{origin.get('preview') or ''}\n"
                        + clip(_opening_text(msg), 600))
                cur["family"] = cur["family"] or str(origin.get("family") or "")
                for s in senders:
                    if s not in cur["senders"]:
                        cur["senders"].append(s)
            else:
                kind = "harness"
                label = str(origin.get("label") or "harness")
                # The summary Claude Code files after a compaction repeats
                # the conversation; it is not an input to summarize again.
                line = "" if label == "compaction summary" else (
                    f"[harness {label}] {origin.get('preview') or ''}")
            if _OPENER_RANK[kind] > _OPENER_RANK[cur["opener"]]:
                cur["opener"] = kind
            if kind == "delivery" and not line.startswith("[opening task"):
                family = str(origin.get("family") or "")
                if family and family not in cur["families"]:
                    cur["families"].append(family)
            if line.strip():
                cur["opening"].append(line.strip())
        elif role == "assistant":
            if cur is None:
                if skip_leading:
                    continue
                cur = _new_exchange(msg)
                out.append(cur)
            cur["has_agent"] = True
            for block in msg.get("blocks") or ():
                btype = block.get("type")
                if btype == "text" and str(block.get("text") or "").strip():
                    cur["agent_texts"].append(str(block["text"]).strip())
                elif btype == "tool" and block.get("name"):
                    name = str(block["name"])
                    cur["tools"][name] = cur["tools"].get(name, 0) + 1
        else:
            continue
        cur["seq_end"] = max(cur["seq_end"], int(msg.get("last_seq", msg.get("seq", -1))))
        if msg.get("ts"):
            cur["ts_end"] = str(msg["ts"])
            cur["ts_start"] = cur["ts_start"] or str(msg["ts"])
    return out


def digest_of(exchange: Dict[str, Any], max_chars: int) -> Dict[str, Any]:
    """The exchange with its ``digest`` (what the models are shown) and the
    character counts, capped at ``max_chars``: three eighths for the opening
    (five eighths when it carries the session's opening task), the rest for
    the agent, whose last text block gets most of it."""
    user_budget = max(200, max_chars * (5 if exchange.get("task") else 3) // 8)
    agent_budget = max(200, max_chars - user_budget)
    opening = "\n".join(exchange.get("opening") or ())
    texts = list(exchange.get("agent_texts") or ())
    lines = [clip(opening, user_budget)] if opening.strip() else []
    if texts:
        earlier = " / ".join(t[:160] for t in texts[:-1][-4:])
        if earlier:
            earlier = clip(earlier, agent_budget // 4)
            lines.append("[agent, earlier] " + earlier)
        lines.append("[agent] " + clip(texts[-1], agent_budget - len(earlier)))
    tools = exchange.get("tools") or {}
    if tools:
        lines.append("[tools] " + ", ".join(
            f"{name}×{count}" for name, count in sorted(tools.items())))
    return {
        **{k: exchange[k] for k in ("seq_start", "seq_end", "ts_start", "ts_end",
                                    "opener", "family", "senders", "tools")},
        "families": list(exchange.get("families") or ()),
        "user_chars": len(opening),
        "agent_chars": sum(len(t) for t in texts),
        "digest": "\n".join(lines),
    }


def _queued_input(doc: Any) -> Any:
    """A Claude Code ``queued_command`` attachment as the user record it stands
    for; any other record unchanged.

    Input that arrives while the agent is mid-turn is not filed as a ``user``
    record: Claude Code writes it as an ``attachment`` whose ``prompt`` is the
    typed text, and ``chat_stream`` reads ``user`` and ``assistant`` records
    only (so does the transcript index). Without this the message is in no
    exchange at all.
    """
    if not isinstance(doc, dict) or doc.get("type") != "attachment":
        return doc
    att = doc.get("attachment")
    if not isinstance(att, dict) or att.get("type") != "queued_command":
        return doc
    prompt = att.get("prompt")
    if not isinstance(prompt, (str, list)) or not prompt:
        return doc
    return {"type": "user", "timestamp": doc.get("timestamp") or att.get("timestamp"),
            "isSidechain": doc.get("isSidechain"),
            "message": {"role": "user", "content": prompt}}


def backfill_since(pol: Dict[str, Any], enabled_at: Any) -> Optional[float]:
    """The time a first read of a session starts from under ``ctxsum_backfill``
    (:func:`read_messages`' ``since``): when the feature was turned on for
    ``none``, ``None`` (the last :data:`BACKFILL_RECORDS` records) for
    ``tail`` or when that moment is not known.

    The cut is a time rather than the transcript's end: a session started
    after the feature was turned on is first read at its first turn end, and
    its end then would drop that whole turn."""
    if pol["backfill"] != BACKFILL_NONE:
        return None
    try:
        return float(enabled_at)
    except (TypeError, ValueError):
        return None


def _record_time(raw: bytes) -> Optional[float]:
    """The ``timestamp`` of one transcript line, as epoch seconds."""
    try:
        value = str(json.loads(raw).get("timestamp") or "")
    except (ValueError, AttributeError):
        return None
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def first_since(source, offsets: Sequence[int], since: float) -> Optional[int]:
    """The index of the first indexed record written at or after ``since``:
    the records are read from the end back to the first one older than it.
    ``None`` when no record the scan reached carries a readable time."""
    total = len(offsets)
    if since <= 0:
        return 0
    seen = False
    with source.open("rb") as fh:
        for index in range(total - 1, -1, -1):
            fh.seek(offsets[index])
            when = _record_time(fh.readline())
            if when is None:
                continue
            seen = True
            if when < since:
                return index + 1
    return 0 if seen else None


def read_messages(name: str, sdef, start: Optional[int],
                  since: Optional[float] = None) -> Dict[str, Any]:
    """The session's chat messages from record ``start`` to the end of its
    transcript. ``start`` ``None`` is a first read: from the first record
    written at or after ``since`` (:func:`backfill_since`; the end when no
    record carries a readable time), or the last :data:`BACKFILL_RECORDS`
    records when ``since`` is ``None``."""
    harness = str(getattr(sdef, "harness", None) or CLAUDE_HARNESS)
    strategy = chat_stream.strategy_for(harness)
    base: Dict[str, Any] = {"harness": harness, "supported": strategy is not None,
                            "source": None, "total": 0, "start": 0, "messages": []}
    if strategy is None:
        return base
    source = transcript_view.source_of(sdef)
    if source is None:
        return base
    offsets = transcript_view.refresh_index(name, source)
    total = len(offsets)
    if start is None or start > total:
        start = None
        if since is not None:
            try:
                start = first_since(source, offsets, since)
            except OSError:
                start = None
            if start is None:
                # no readable time: "only what comes after" starts at the end
                start = total
        if start is None:
            start = max(0, total - BACKFILL_RECORDS)

    def records():
        # The index holds user and assistant records only, and seq is a
        # position in it. Mid-turn input is neither (see _queued_input), so
        # the bytes between indexed records are read as well: such a record
        # takes the seq of the content record that follows it, which keeps a
        # read that resumes at that seq from losing or repeating it.
        with source.open("rb") as fh:
            pos = 0
            if start > 0:
                fh.seek(offsets[start - 1])
                fh.readline()
                pos = fh.tell()
            seq = start
            for raw in fh:
                if not raw.endswith(b"\n"):
                    break                       # a record still being written
                here, pos = pos, pos + len(raw)
                indexed = seq < total and here == offsets[seq]
                if not indexed and b"queued_command" not in raw:
                    continue
                try:
                    doc = json.loads(raw)
                except ValueError:
                    doc = None
                if indexed:
                    seq += 1
                    if doc is not None:
                        yield seq - 1, doc
                elif doc is not None:
                    queued = _queued_input(doc)
                    if queued is not doc:
                        yield seq, queued

    try:
        messages = chat_stream.assemble_records(strategy, records())
    except OSError:
        messages = []
    return {**base, "source": str(source), "total": total, "start": start,
            "messages": messages}


# --------------------------------------------------------------------------- #
# the Jev question
# --------------------------------------------------------------------------- #
QUESTION_ID = "segment"
INSTRUCTIONS = (
    "`segment_so_far` lists the exchanges between a user and an AI coding agent "
    "that are being collected into one summary section. `latest_exchange` is the "
    "exchange that just ended. What should happen to the section?"
)
_CONTINUE = (
    "The latest exchange continues the same subject or task as the section so "
    "far, or the section is empty. Keep collecting."
)
_TOPIC_CHANGE = (
    "The latest exchange starts a different subject, task or request than the "
    "section so far. The section should be closed and summarized before it."
)
_CONCLUDED = (
    "The latest exchange concludes the section's subject: a decision was made, "
    "the task was reported finished, or the question was answered. The section "
    "should be closed and summarized including it."
)
_NOTHING = (
    "The latest exchange carries nothing worth recording: an acknowledgement, a "
    "status ping, an automated notice with no decision or result, or an "
    "interrupted turn."
)
#: The Choice per boundary setting: option -> (criteria, action). The option
#: that changes nothing comes first (Jev leans toward the first option).
CHOICES: Dict[str, Tuple[Tuple[str, str, str], ...]] = {
    "before": (("continue", _CONTINUE, ACTION_CONTINUE),
               ("close", _TOPIC_CHANGE, ACTION_CLOSE_BEFORE),
               ("nothing", _NOTHING, ACTION_NOTHING)),
    "after": (("continue", _CONTINUE, ACTION_CONTINUE),
              ("close", _CONCLUDED, ACTION_CLOSE_AFTER),
              ("nothing", _NOTHING, ACTION_NOTHING)),
    "both": (("continue", _CONTINUE, ACTION_CONTINUE),
             ("close_before", _TOPIC_CHANGE, ACTION_CLOSE_BEFORE),
             ("close_after", _CONCLUDED, ACTION_CLOSE_AFTER),
             ("nothing", _NOTHING, ACTION_NOTHING)),
}


def build_request(so_far: Sequence[str], latest: str, max_chars: int,
                  boundary: str) -> Tuple[Dict[str, Any], Dict[str, dict]]:
    """``(state, questions)`` for :func:`jev.system_one`. ``so_far`` is the
    open segment's digests, oldest first; the newest are kept when the cap
    cuts them."""
    latest = clip(latest, max_chars // 2)
    budget = max(0, max_chars - len(latest))
    kept: List[str] = []
    for index in range(len(so_far) - 1, -1, -1):
        line = f"{index + 1}. " + clip(so_far[index], 400)
        if len(line) > budget:
            break
        kept.append(line)
        budget -= len(line)
    state = {"segment_so_far": "\n".join(reversed(kept)) or "(empty)",
             "latest_exchange": latest}
    questions = {QUESTION_ID: {
        "type": "choice", "instructions": INSTRUCTIONS,
        "criteria": {key: criteria for key, criteria, _ in CHOICES[boundary]},
    }}
    return state, questions


def decide(response: Dict[str, Any], min_confidence: float, boundary: str,
           segment_empty: bool) -> Tuple[str, Dict[str, Any]]:
    """The action to apply and the answer it came from. An unknown option, a
    confidence under the threshold, or a close-before on an empty segment is
    ``continue``."""
    answer = (response.get("answers") or {}).get(QUESTION_ID) or {}
    actions = {key: action for key, _, action in CHOICES[boundary]}
    action = actions.get(str(answer.get("choice") or ""))
    try:
        confidence = float(answer.get("confidence"))
    except (TypeError, ValueError):
        confidence = 0.0
    if action is None or confidence < min_confidence:
        action = ACTION_CONTINUE
    if segment_empty and action == ACTION_CLOSE_BEFORE:
        action = ACTION_CONTINUE
    return action, answer


# --------------------------------------------------------------------------- #
# the summary prompts
# --------------------------------------------------------------------------- #
_RULES = (
    "규칙:\n"
    "- 한국어로 쓴다.\n"
    "- 입력에 없는 사실을 쓰지 않는다.\n"
    "- 명령, 경로, 식별자, 이슈 id는 원문 그대로 둔다.\n"
    "- JSON 객체 하나만 출력한다. 코드 펜스나 설명을 붙이지 않는다.\n"
)


_EVENT_RULE = (
    "- 「사건」 절의 항목(thread 글, 질문과 답, plan 결정, gate)을 요약에서 다룰 때는 "
    "그 항목의 id(m-…, qa-…, ask2-… 등)를 원문 그대로 괄호 안에 적는다. "
    "목록에 없는 id를 만들지 않는다.\n"
)


# Each summary request is two parts (claunch-5cijd.8). The first is the
# instructions: it depends on ``ctxsum_summary_length`` and on nothing else,
# so every call of a kind begins with the same bytes whatever the session, the
# time or the content. The second is what the call is about, ordered from what
# changes slowly (the session's goal, its cumulative summary) to what is new
# (the segment). A provider's prompt cache matches a request by its leading
# bytes; a value that changes per call in the first part would end the match
# there. ``*_parts`` returns ``(instructions, content)``; the request sends
# the instructions as the system message (:func:`briefing.call_llm`).
def segment_parts(digests: Sequence[str], goal: str, length: str,
                  events: Sequence[str] = ()) -> Tuple[str, str]:
    """``events`` are the segment's event lines (:func:`ctxsum_events.
    prompt_lines`): id, kind, who and one line of text each."""
    limit = LENGTHS[length]["summary"]
    body = "\n\n".join(f"### 교환 {i + 1}\n{d}" for i, d in enumerate(digests))
    if events:
        body += ("\n\n## 사건\n이 구간의 시간대에 저장소에 기록된 사건이다. "
                 "형식: id [종류, 작성자] 원문 한 줄.\n" + "\n".join(events))
    instructions = (
        "아래는 사용자와 AI 코딩 에이전트 세션이 나눈 대화의 한 구간이다. "
        "교환마다 입력([user], [mesh], [thread] 등)과 에이전트의 답([agent])이 있다. "
        "이 구간을 요약하라.\n\n" + _RULES + _EVENT_RULE + refgraph.MODEL_RULE +
        "\n출력 형식:\n"
        '{"title": "40자 이내 한 줄", '
        f'"summary": "3~5문장, {limit}자 이내: 사용자가 요청한 것, 에이전트가 한 것, 결과", '
        '"decisions": ["사용자 또는 에이전트가 정한 것, 항목당 80자 이내, 최대 5개"], '
        '"open": ["사용자의 답이나 확인을 기다리는 것, 최대 5개"], '
        + refgraph.MODEL_FORMAT + '}\n'
    )
    content = ((f"세션의 목표: {goal}\n\n" if goal else "")
               + "## 구간\n" + body + "\n")
    return instructions, content


def segment_prompt(digests: Sequence[str], goal: str, length: str,
                   events: Sequence[str] = ()) -> str:
    """Both parts of :func:`segment_parts` as one text."""
    instructions, content = segment_parts(digests, goal, length, events)
    return instructions + "\n" + content


def session_parts(previous: Optional[Dict[str, Any]], segment: Dict[str, Any],
                  length: str) -> Tuple[str, str]:
    limit = LENGTHS[length]["progress"]
    instructions = (
        "아래는 한 세션의 누적 요약과, 방금 끝난 구간의 요약이다. "
        "새 구간을 반영해 누적 요약을 다시 써라.\n\n" + _RULES +
        "\n출력 형식:\n"
        '{"goal": "세션의 목표 한 줄, 80자 이내", '
        '"state": "현재 상태 한두 문장, 160자 이내", '
        f'"progress": ["경과, 시간순, 항목당 100자 이내, 최대 {limit}개. 넘으면 오래된 항목을 합친다"], '
        '"open": ["사용자의 답이나 확인을 기다리는 것. 해결된 항목은 뺀다. 최대 5개"]}\n'
    )
    content = (
        "## 이전 누적 요약\n"
        + (json.dumps(previous, ensure_ascii=False) if previous else "(없음: 첫 구간이다)")
        # The relation candidates are the reference graph's (claunch-5cijd.15),
        # not part of what the session summary folds in.
        + "\n\n## 새 구간 요약\n"
        + json.dumps({k: v for k, v in segment.items() if k != "relations"},
                     ensure_ascii=False) + "\n"
    )
    return instructions, content


def session_prompt(previous: Optional[Dict[str, Any]], segment: Dict[str, Any],
                   length: str) -> str:
    """Both parts of :func:`session_parts` as one text."""
    instructions, content = session_parts(previous, segment, length)
    return instructions + "\n" + content


def parse_json(text: str) -> Optional[Dict[str, Any]]:
    """The JSON object in a model's answer, or ``None``."""
    text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", (text or "").strip())
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        doc = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def _strings(value: Any, limit: int) -> List[str]:
    if not isinstance(value, list):
        return []
    return [str(v).strip() for v in value if str(v).strip()][:limit]


def segment_fields(doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    summary = str(doc.get("summary") or "").strip()
    if not summary:
        return None
    return {"title": str(doc.get("title") or "").strip()[:80], "summary": summary,
            "decisions": _strings(doc.get("decisions"), 5),
            "open": _strings(doc.get("open"), 5),
            # Relation candidates for the reference graph (claunch-5cijd.15),
            # read once from this answer and never asked for again.
            "relations": refgraph.model_candidates(doc)}


def session_fields(doc: Dict[str, Any], length: str) -> Optional[Dict[str, Any]]:
    state = str(doc.get("state") or "").strip()
    goal = str(doc.get("goal") or "").strip()
    if not (state or goal):
        return None
    return {"goal": goal, "state": state,
            "progress": _strings(doc.get("progress"), LENGTHS[length]["progress"]),
            "open": _strings(doc.get("open"), 5)}


def _bullets(title: str, items: Sequence[str]) -> str:
    return f"\n\n{title}:\n" + "\n".join(f"- {i}" for i in items) if items else ""


def segment_body(fields: Dict[str, Any]) -> str:
    return (fields["summary"] + _bullets("결정", fields["decisions"])
            + _bullets("대기", fields["open"]))


def session_body(fields: Dict[str, Any]) -> str:
    head = "\n".join(line for line in (
        f"목표: {fields['goal']}" if fields["goal"] else "",
        f"상태: {fields['state']}" if fields["state"] else "") if line)
    return head + _bullets("경과", fields["progress"]) + _bullets("대기", fields["open"])


# --------------------------------------------------------------------------- #
# the summarizer
# --------------------------------------------------------------------------- #
class Summarizer:
    """Reads a session's new exchanges into the ledger, decides where its
    segments end, and writes the summaries. One pass per session at a time."""

    def __init__(self, ledger: Optional[ctxsum_store.Ledger] = None,
                 collector: Optional[ctxsum_events.Collector] = None) -> None:
        self._ledger = ledger
        self._locks: Dict[str, asyncio.Lock] = {}
        #: Reads the session's events from their stores (stage 2). ``None``
        #: files no events; the summaries are then stage 1's.
        self.collector = collector
        #: ``async (session, segment_id, candidates)`` that records a closed
        #: segment's relation candidates in the reference graph
        #: (:meth:`refgraph_extract.Scanner.record_model`). ``None``: none
        #: are recorded.
        self.refgraph = None

    @property
    def ledger(self) -> ctxsum_store.Ledger:
        if self._ledger is None:
            self._ledger = ctxsum_store.Ledger()
        return self._ledger

    def _lock(self, name: str) -> asyncio.Lock:
        return self._locks.setdefault(name, asyncio.Lock())

    # one pass ----------------------------------------------------------- #
    async def process(self, name: str, sdef, *, turn_ended: bool,
                      cfg: Optional[Dict[str, Any]] = None,
                      close: bool = False, scoped: bool = True) -> Dict[str, Any]:
        """Read what is new, file it, close what is due, summarize.

        ``turn_ended`` says the session is not in a turn, so its last
        exchange is complete. ``close`` closes the open segment whatever the
        caps and Jev say (the manual refresh). ``scoped`` applies
        ``ctxsum_scope``; the manual refresh passes false, a person asked
        for that session by name.
        """
        async with self._lock(name):
            if cfg is None:
                cfg = await asyncio.to_thread(store.daemon_config)
            result = await self._ingest(name, sdef, cfg, turn_ended, close, scoped)
            if not result.get("skipped"):
                # before the summaries: a segment that just closed is
                # summarized with the events of its span
                result["events"] = await self._collect(name, sdef)
            if result.get("closed") or close:
                result["summaries"] = await self._summarize(name, cfg)
            return result

    async def _collect(self, name: str, sdef, *, final: bool = False) -> Dict[str, Any]:
        """File the session's events and attach them to segments. Never
        raises: the conversation's summary does not depend on it."""
        try:
            if self.collector is None or sdef is None:
                attached = await asyncio.to_thread(
                    ctxsum_events.attach, name, self.ledger, final=final)
                return {"new": 0, "updated": 0, "attached": attached, "errors": {}}
            return await asyncio.to_thread(
                self.collector.collect, name, sdef, self.ledger, final=final)
        except Exception as exc:
            log.exception("context summary: collecting events of %r failed", name)
            return {"new": 0, "updated": 0, "attached": 0, "errors": {"collect": str(exc)[:200]}}

    async def _out_of_scope(self, name: str, sdef, pol: Dict[str, Any],
                            start: Optional[int], now: float,
                            since: Optional[float] = None) -> Optional[str]:
        """Why the session is outside ``ctxsum_scope``, or ``None`` when it
        is inside. Under ``user_origin`` a session with no person's exchange
        on file has its new messages scanned for one; how far the scan got
        is kept apart from the cursor, so the session's first real read
        still starts where a fresh one does."""
        led = self.ledger
        if pol["scope"] == SCOPE_LISTED:
            return None if name in pol["scope_sessions"] else "out_of_scope:not_listed"
        if pol["scope"] != SCOPE_USER or await asyncio.to_thread(led.has_opener, name, "user"):
            return None
        key = ctxsum_store.SCOPE_SCAN_PREFIX + name
        scan = await asyncio.to_thread(led.state, key)
        scan = scan if isinstance(scan, dict) else {}
        read = None
        if scan.get("source"):
            read = await asyncio.to_thread(read_messages, name, sdef, int(scan.get("seq") or 0))
            if read["source"] != scan["source"] or int(scan.get("seq") or 0) > read["total"]:
                read = None                         # another file, or a shorter one
        if read is None:
            read = await asyncio.to_thread(read_messages, name, sdef, start, since)
        if not read["supported"] or read["source"] is None:
            return None                             # the usual skip says why
        exchanges = build_exchanges(
            read["messages"], opening_task=str(getattr(sdef, "task", "") or ""),
            task_from=str(getattr(sdef, "parent", "") or "user"))
        if any(e["opener"] == "user" for e in exchanges):
            await asyncio.to_thread(led.delete_state, key)
            return None
        await asyncio.to_thread(
            led.set_state, key, {"source": read["source"], "seq": read["total"]}, now)
        return "out_of_scope:no_user_exchange"

    async def _ingest(self, name: str, sdef, cfg: Dict[str, Any],
                      turn_ended: bool, close: bool, scoped: bool = True) -> Dict[str, Any]:
        pol = policy(cfg)
        led = self.ledger
        now = time.time()
        result: Dict[str, Any] = {"session": name, "exchanges": 0, "closed": [],
                                  "judgments": []}
        cursor = await asyncio.to_thread(led.cursor, name)
        start = int(cursor["next_seq"]) if cursor and cursor.get("source") else None
        # A first read starts where ctxsum_backfill says (claunch-5cijd.8). The
        # manual refresh (scoped false) keeps the last BACKFILL_RECORDS: a
        # person asked for that session by name, the feature may be off.
        since = None
        if scoped and start is None and pol["backfill"] == BACKFILL_NONE:
            enabled_at = await asyncio.to_thread(led.state, ENABLED_AT_KEY)
            if enabled_at is None:
                # turned on without PUT /api/ctxsum: this first read is the
                # earliest the summarizer knows of it
                enabled_at = now
                await asyncio.to_thread(led.set_state, ENABLED_AT_KEY, now, now)
            since = backfill_since(pol, enabled_at)
        if scoped and pol["scope"] != SCOPE_ALL:
            reason = await self._out_of_scope(name, sdef, pol, start, now, since)
            if reason:
                # The cursor's position is left alone: when the session comes
                # into scope it is read from where it was last filed.
                await asyncio.to_thread(led.set_cursor, name, now=now, skip_reason=reason)
                result["skipped"] = reason
                return result
        read = await asyncio.to_thread(read_messages, name, sdef, start, since)
        if not read["supported"] or read["source"] is None:
            reason = ("no_transcript" if read["supported"]
                      else f"unsupported_harness:{read['harness']}")
            await asyncio.to_thread(
                led.set_cursor, name, now=now, harness=read["harness"], skip_reason=reason)
            result["skipped"] = reason
            return result
        source = read["source"]
        fresh = start is None
        if cursor and cursor.get("source") and (
                cursor["source"] != source or int(cursor["next_seq"]) > read["total"]):
            # Another file, or a shorter one: seq starts over, so the open
            # segment cannot take exchanges from it.
            segment = await asyncio.to_thread(led.open_segment, name)
            if segment is not None:
                await self._close(name, segment["id"], "source_change", now, result)
            read = await asyncio.to_thread(read_messages, name, sdef, None, since)
            fresh = True
        exchanges = build_exchanges(
            read["messages"], skip_leading=fresh and read["start"] > 0,
            opening_task=str(getattr(sdef, "task", "") or ""),
            task_from=str(getattr(sdef, "parent", "") or "user"))
        next_seq = read["total"]
        if exchanges and not (turn_ended and exchanges[-1]["has_agent"]):
            next_seq = exchanges[-1]["seq_start"]
            exchanges = exchanges[:-1]
        for index, raw in enumerate(exchanges):
            exchange = digest_of(raw, pol["exchange_max_chars"])
            if index == len(exchanges) - 1 and turn_ended:
                filed = await self._judge_and_file(name, source, exchange, cfg, pol,
                                                   now, result)
            else:
                filed = await self._file(name, source, exchange, False, now)
            if filed is not None:
                result["exchanges"] += 1
                await self._apply_caps(name, pol, now, result)
        if close:
            segment = await asyncio.to_thread(led.open_segment, name)
            if segment is not None:
                await self._close(name, segment["id"], "manual", now, result)
        await asyncio.to_thread(
            led.set_cursor, name, now=now, harness=read["harness"], source=source,
            next_seq=next_seq, skip_reason="")
        return result

    async def _file(self, name: str, source: str, exchange: Dict[str, Any],
                    noise: bool, now: float) -> Optional[Tuple[int, int]]:
        """``(exchange id, segment id)``, or ``None`` when already on file."""
        led = self.ledger

        def work():
            segment = led.open_segment(name)
            segment_id = segment["id"] if segment else led.new_segment(
                name, source, exchange["seq_start"], exchange["ts_start"], now)
            exchange_id = led.add_exchange(segment_id, name, source, exchange,
                                           noise=noise, now=now)
            return None if exchange_id is None else (exchange_id, segment_id)
        return await asyncio.to_thread(work)

    async def _close(self, name: str, segment_id: int, closed_by: str, now: float,
                     result: Dict[str, Any]) -> None:
        status = await asyncio.to_thread(
            self.ledger.close_segment, segment_id, closed_by, now)
        result["closed"].append({"segment": segment_id, "by": closed_by, "status": status})

    async def _apply_caps(self, name: str, pol: Dict[str, Any], now: float,
                          result: Dict[str, Any]) -> None:
        led = self.ledger
        segment = await asyncio.to_thread(led.open_segment, name)
        if segment is None:
            return
        if segment["chars"] >= pol["segment_max_chars"]:
            cap = "char_cap"
        elif segment["exchange_count"] >= pol["segment_max_exchanges"]:
            cap = "exchange_cap"
        elif now - segment["opened_at"] >= pol["segment_max_age"]:
            cap = "age_cap"
        else:
            return
        await asyncio.to_thread(
            led.add_judgment, name, judge="cap", action=ACTION_CLOSE_AFTER, now=now,
            segment_id=segment["id"], reason=cap)
        await self._close(name, segment["id"], cap, now, result)

    async def _judge_and_file(self, name: str, source: str, exchange: Dict[str, Any],
                              cfg: Dict[str, Any], pol: Dict[str, Any], now: float,
                              result: Dict[str, Any]) -> Optional[Tuple[int, int]]:
        led = self.ledger
        segment = await asyncio.to_thread(led.open_segment, name)
        rows = await asyncio.to_thread(led.exchanges, segment["id"]) if segment else []
        if any(r["seq_start"] == exchange["seq_start"] and r["source"] == source
               for r in rows):
            return None
        so_far = [r["digest"] for r in rows if not r["noise"]]
        row: Dict[str, Any] = {"judge": "fallback", "action": ACTION_CONTINUE}
        api_key, _ = jev.resolve_key(cfg)
        if not jev_wanted(exchange, pol["jev_openers"]):
            # Not a failure: the rule says this exchange is filed unjudged.
            row.update({"judge": "rule", "reason": "machine_opener"})
        elif not api_key:
            row["reason"] = "no_key"
        elif (await asyncio.to_thread(led.budget, cfg, now))["jev_exceeded"]:
            row["reason"] = "budget"
        else:
            state, questions = build_request(
                so_far, exchange["digest"], pol["jev_max_chars"], pol["jev_boundary"])
            row["chars"] = len(state["segment_so_far"]) + len(state["latest_exchange"])
            try:
                response = await jev.system_one(
                    cfg, state, questions, key=api_key,
                    model=jev.model_for(cfg, FEATURE), feature=FEATURE, session=name)
            except jev.JevError as exc:
                row["reason"] = f"jev_error: {exc}"
            else:
                action, answer = decide(response, pol["jev_min_confidence"],
                                        pol["jev_boundary"], not so_far)
                confidence = answer.get("confidence")
                row.update({
                    "judge": "jev", "action": action,
                    "choice": str(answer.get("choice") or ""),
                    "confidence": confidence if isinstance(confidence, (int, float)) else None,
                    "probabilities": answer.get("probabilities") or {},
                    "model": str(response.get("model") or ""),
                    "usage": response.get("usage") or {},
                })
                tokens, estimated = ctxsum_store.tokens_of(
                    response.get("usage"), prompt_chars=row["chars"])
                await asyncio.to_thread(
                    led.add_spend, ctxsum_store.SPEND_JEV_SEGMENT, tokens, now=now,
                    session=name, estimated=estimated, usage=response.get("usage"))
        action = row["action"]
        if action == ACTION_CLOSE_BEFORE and segment is not None:
            await self._close(name, segment["id"], "jev", now, result)
        filed = await self._file(name, source, exchange, action == ACTION_NOTHING, now)
        if filed is None:
            return None
        exchange_id, segment_id = filed
        await asyncio.to_thread(
            led.add_judgment, name, now=now, segment_id=segment_id,
            exchange_id=exchange_id, **row)
        result["judgments"].append({k: row.get(k) for k in
                                    ("judge", "action", "choice", "confidence", "reason")})
        if action == ACTION_CLOSE_AFTER:
            await self._close(name, segment_id, "jev", now, result)
        return filed

    # caps on the clock -------------------------------------------------- #
    async def sweep(self, name: str, *, live: bool,
                    cfg: Optional[Dict[str, Any]] = None, sdef=None) -> Dict[str, Any]:
        """Close the session's open segment when it has sat past the idle or
        age cap, or when the session is gone (``live`` false). With ``sdef``
        the session's events are read once more before the segment is
        summarized; a session that is gone leaves its unattached events to
        its last segment."""
        async with self._lock(name):
            if cfg is None:
                cfg = await asyncio.to_thread(store.daemon_config)
            pol = policy(cfg)
            now = time.time()
            result: Dict[str, Any] = {"session": name, "closed": []}
            segment = await asyncio.to_thread(self.ledger.open_segment, name)
            if segment is None:
                return result
            if not live:
                cap = "session_end"
            elif (now - segment["touched_at"] >= pol["segment_idle"]
                  and segment["chars"] >= pol["segment_idle_min_chars"]):
                cap = "idle_cap"
            elif now - segment["opened_at"] >= pol["segment_max_age"]:
                cap = "age_cap"
            else:
                return result
            await asyncio.to_thread(
                self.ledger.add_judgment, name, judge="cap", action=ACTION_CLOSE_AFTER,
                now=now, segment_id=segment["id"], reason=cap)
            await self._close(name, segment["id"], cap, now, result)
            result["events"] = await self._collect(name, sdef, final=not live)
            result["summaries"] = await self._summarize(name, cfg)
            return result

    # summaries ---------------------------------------------------------- #
    async def _summarize(self, name: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
        """Summarize every closed segment that has no summary yet, then fold
        each into the session summary, oldest first. Stops at the first
        failure so the cumulative summary never skips a segment.

        A call the budget does not allow is not made and files nothing: the
        session is marked as deferred and the clock comes back to it
        (:meth:`catch_up`) once the window has room again."""
        led = self.ledger
        deferred_key = ctxsum_store.DEFERRED_PREFIX + name
        pol = policy(cfg)
        length, timeout = pol["summary_length"], pol["llm_timeout"]
        out: Dict[str, Any] = {"segments": 0, "revisions": 0}
        llm = await asyncio.to_thread(llm_for, cfg)
        if not briefing.llm_configured(llm):
            out["error"] = "llm_not_configured"
            return out
        meta = {"provider": str(llm.get("provider") or ""), "model": str(llm.get("model") or "")}

        async def over_budget() -> bool:
            if not (await asyncio.to_thread(led.budget, cfg))["exceeded"]:
                return False
            await asyncio.to_thread(led.set_state, deferred_key,
                                    {"at": time.time()}, time.time())
            out["error"] = "budget_exceeded"
            return True

        async def ask(parts: Tuple[str, str], purpose: str):
            instructions, content = parts
            try:
                answer = await briefing.call_llm(
                    llm, content, timeout=timeout, session=name, purpose=purpose,
                    feature=FEATURE, system=instructions)
            except briefing.BriefingError as exc:
                return None, str(exc)[:300], {}
            reported = getattr(answer, "usage", None)
            tokens, estimated = ctxsum_store.tokens_of(
                reported, prompt_chars=len(instructions) + len(content),
                completion_tokens=answer.completion_tokens)
            await asyncio.to_thread(led.add_spend, purpose, tokens, now=time.time(),
                                    session=name, estimated=estimated, usage=reported)
            prompt_tokens, cached_tokens = ctxsum_store.cache_of(reported)
            return answer.text, "", {"completion_tokens": answer.completion_tokens,
                                     "finish_reason": answer.finish_reason,
                                     "prompt_tokens": prompt_tokens,
                                     "cached_tokens": cached_tokens}

        for segment in await asyncio.to_thread(led.unsummarized, name):
            if await over_budget():
                return out
            rows = await asyncio.to_thread(led.exchanges, segment["id"])
            digests = [r["digest"] for r in rows if not r["noise"]]
            current = await asyncio.to_thread(led.session_summary, name)
            goal = str(((current or {}).get("fields") or {}).get("goal") or "")
            events = ctxsum_events.prompt_lines(
                await asyncio.to_thread(led.events, name, segment_id=segment["id"]))
            text, error, usage = await ask(
                segment_parts(digests, goal, length, events), "segment")
            fields = segment_fields(parse_json(text) or {}) if text else None
            if fields is None:
                error = error or "unparsable"
                await asyncio.to_thread(
                    led.add_segment_summary, segment["id"], name, fmt=FORMAT, ok=False,
                    now=time.time(), body=text or "", usage=usage, error=error, **meta)
                out["error"] = error
                return out
            await asyncio.to_thread(
                led.add_segment_summary, segment["id"], name, fmt=FORMAT, ok=True,
                now=time.time(), title=fields["title"], body=segment_body(fields),
                fields=fields, usage=usage, **meta)
            out["segments"] += 1
            await self._record_relations(name, segment["id"], fields["relations"])
        for segment in await asyncio.to_thread(led.unfolded, name):
            if await over_budget():
                return out
            summary = await asyncio.to_thread(led.segment_summary, segment["id"])
            current = await asyncio.to_thread(led.session_summary, name)
            previous = (current or {}).get("fields") or None
            text, error, usage = await ask(
                session_parts(previous, summary["fields"], length), "session")
            fields = session_fields(parse_json(text) or {}, length) if text else None
            if fields is None:
                error = error or "unparsable"
                await asyncio.to_thread(
                    led.add_session_summary, name, segment["id"], fmt=FORMAT, ok=False,
                    now=time.time(), body=text or "", usage=usage, error=error, **meta)
                out["error"] = error
                return out
            await asyncio.to_thread(
                led.add_session_summary, name, segment["id"], fmt=FORMAT, ok=True,
                now=time.time(), body=session_body(fields), fields=fields,
                usage=usage, **meta)
            out["revisions"] += 1
        await asyncio.to_thread(led.delete_state, deferred_key)
        return out

    async def _record_relations(self, name: str, segment_id: int,
                                candidates: Sequence[Dict[str, Any]]) -> None:
        """Hand the segment's relation candidates to the reference graph
        (:attr:`refgraph`, set by the graph's install). Once per segment:
        a summary is written once, and so are its candidates. A failure
        here never fails the summary."""
        if not candidates or self.refgraph is None:
            return
        try:
            await self.refgraph(name, segment_id, candidates)
        except Exception:  # noqa: BLE001 -- the graph is an extra
            log.warning("refgraph: model relations of %s/%s not recorded", name,
                        segment_id, exc_info=True)

    async def catch_up(self, name: str, cfg: Optional[Dict[str, Any]] = None
                       ) -> Dict[str, Any]:
        """Write the summaries the budget deferred for one session. A failure
        other than the budget clears the mark: that segment is then retried
        the way any failed summary is, at the session's next close."""
        async with self._lock(name):
            if cfg is None:
                cfg = await asyncio.to_thread(store.daemon_config)
            out = await self._summarize(name, cfg)
            if out.get("error") not in (None, "budget_exceeded"):
                await asyncio.to_thread(
                    self.ledger.delete_state, ctxsum_store.DEFERRED_PREFIX + name)
            return {"session": name, "summaries": out}

    # reads -------------------------------------------------------------- #
    def session_view(self, name: str) -> Dict[str, Any]:
        led = self.ledger
        segments = []
        for segment in led.segments(name):
            summary = led.segment_summary(segment["id"])
            segments.append({**segment, "title": (summary or {}).get("title") or "",
                             "summarized": summary is not None})
        events = led.events(name, limit=EVENTS_IN_VIEW)
        counts: Dict[int, int] = {}
        for event in led.events(name):
            if event["segment_id"] is not None:
                counts[event["segment_id"]] = counts.get(event["segment_id"], 0) + 1
        for segment in segments:
            segment["events"] = counts.get(segment["id"], 0)
        return {"session": name, "cursor": led.cursor(name),
                "summary": led.session_summary(name), "segments": segments,
                "events": events, "unanswered": led.unanswered_events(name)}

    def events_view(self, name: str, *, kind: Optional[str] = None,
                    unanswered: bool = False, limit: int = 200) -> Dict[str, Any]:
        led = self.ledger
        rows = led.unanswered_events(name) if unanswered else led.events(name)
        if kind:
            rows = [r for r in rows if r["kind"] == kind]
        return {"session": name, "events": rows[-limit:],
                "unanswered": len(led.unanswered_events(name))}

    def segment_view(self, name: str, segment_id: int) -> Optional[Dict[str, Any]]:
        led = self.ledger
        segment = led.segment(segment_id)
        if segment is None or segment["session"] != name:
            return None
        return {"segment": segment, "summary": led.segment_summary(segment_id),
                "exchanges": led.exchanges(segment_id),
                "events": led.events(name, segment_id=segment_id)}


# --------------------------------------------------------------------------- #
# the clock
# --------------------------------------------------------------------------- #
class ContextSummaryClock:
    """Watches every live session's busy -> idle edge and runs one summarizer
    pass for the turn that just ended; between turns it closes segments that
    sat past the idle or age cap. In memory only: after a daemon restart a
    session is read again at its next turn end, from its ledger cursor."""

    def __init__(self, manager, summarizer: Summarizer, *, poll: float = POLL,
                 settle: float = SETTLE, tree: Any = None,
                 tree_poll: float = ctxsum_tree.TREE_POLL) -> None:
        self.manager = manager
        self.summarizer = summarizer
        #: The stage 3 service (:class:`ctxsum_tree.Tree`); its pass runs
        #: from this clock every ``tree_poll`` seconds, one at a time.
        self.tree = tree
        self.tree_poll = tree_poll
        self._tree_at = float("-inf")
        self._deferred_at = float("-inf")
        self.poll = poll
        self.settle = settle
        self._busy_seen: Dict[str, bool] = {}
        #: whether this clock has already cleared enabled_at for the current
        #: off period (one delete per period, not one per tick)
        self._off_seen = False
        self._defs: Dict[str, Any] = {}
        self._running: set = set()
        self._task: Optional[asyncio.Task] = None
        self._jobs: set = set()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def shutdown(self) -> None:
        task, self._task = self._task, None
        tasks = [t for t in (task, *self._jobs) if t is not None]
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t

    async def _run(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.poll)
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("context summary clock tick failed")

    def _spawn(self, name: str, coro) -> None:
        async def job():
            try:
                await coro
            except Exception:
                log.exception("context summary pass for %r failed", name)
            finally:
                self._running.discard(name)
        self._running.add(name)
        task = asyncio.get_running_loop().create_task(job())
        self._jobs.add(task)
        task.add_done_callback(self._jobs.discard)

    def scan(self) -> Tuple[List[Any], Dict[str, str]]:
        """``(sessions whose turn just ended, status by live session name)``.
        Status reads only; public for the tests."""
        due: List[Any] = []
        statuses: Dict[str, str] = {}
        self._defs = {}
        for session in self.manager.list():
            name = session.sdef.name
            self._defs[name] = session.sdef
            try:
                status = session.status()
            except Exception:
                continue
            statuses[name] = status
            if status == STATUS_BUSY:
                self._busy_seen[name] = True
            elif status == STATUS_IDLE and self._busy_seen.get(name) \
                    and name not in self._running:
                idle_for = session.idle_since()
                if idle_for is not None and idle_for >= self.settle:
                    self._busy_seen[name] = False
                    due.append(session)
        for name in list(self._busy_seen):
            if name not in statuses:
                del self._busy_seen[name]
        return due, statuses

    @periodic_stats.measured(periodic_stats.CTXSUM_TICK)
    async def tick(self) -> None:
        try:
            cfg = await asyncio.to_thread(store.daemon_config)
        except store.StoreError as exc:
            log.warning("context summary: config unreadable, skipping: %s", exc)
            return
        enabled = policy(cfg)["enabled"]
        if not enabled and not self._off_seen:
            # Turned off without PUT /api/ctxsum (the CLI, the config doc): the
            # next switch-on gets a fresh enabled_at, so a first read does not
            # start at the old one (claunch-5cijd.8). Done before the tree pass
            # starts, so the two never use the ledger at the same time.
            self._off_seen = True
            ledger = getattr(self.summarizer, "ledger", None)
            if ledger is not None:
                await asyncio.to_thread(ledger.delete_state, ENABLED_AT_KEY)
        elif enabled:
            self._off_seen = False
        self._tree_pass(cfg, llm=enabled)
        if not enabled:
            self._busy_seen.clear()
            return
        due, statuses = self.scan()
        for session in due:
            name = session.sdef.name
            self._spawn(name, self.summarizer.process(
                name, session.sdef, turn_ended=True, cfg=cfg))
        for segment in await asyncio.to_thread(self.summarizer.ledger.open_segments):
            name = segment["session"]
            status = statuses.get(name)
            if name in self._running or status == STATUS_BUSY:
                continue
            live = status is not None and status != STATUS_EXITED
            self._spawn(name, self.summarizer.sweep(
                name, live=live, cfg=cfg, sdef=self._defs.get(name)))
        await self._catch_up(cfg)

    def _tree_pass(self, cfg: Dict[str, Any], *, llm: bool) -> None:
        """Start the stage 3 pass when one is due. It runs whether or not the
        ``ctxsum`` setting is on (claunch-5cijd.7): placing by the issue and
        spawn rules, filing the touches and settling the stack call nothing
        outside the daemon. ``llm`` is the setting: off, the pass leaves out
        the topic rule (Jev) and the group summaries (the ``llm:`` backend)."""
        if self.tree is not None and TREE_JOB not in self._running \
                and time.monotonic() - self._tree_at >= self.tree_poll:
            self._tree_at = time.monotonic()
            self._spawn(TREE_JOB, self.tree.tick(cfg, llm=llm))

    async def _catch_up(self, cfg: Dict[str, Any]) -> None:
        """Every :data:`DEFERRED_POLL` seconds, while the budget has room:
        summarize for the sessions it deferred, oldest mark first."""
        if time.monotonic() - self._deferred_at < DEFERRED_POLL:
            return
        self._deferred_at = time.monotonic()
        ledger = self.summarizer.ledger
        waiting = await asyncio.to_thread(ledger.states, ctxsum_store.DEFERRED_PREFIX)
        if not waiting or (await asyncio.to_thread(ledger.budget, cfg))["exceeded"]:
            return
        started = 0
        for name in waiting:
            if started >= DEFERRED_PER_PASS:
                break
            if name in self._running:
                continue
            self._spawn(name, self.summarizer.catch_up(name, cfg))
            started += 1


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
_NUMBERS = {
    "segment_max_chars": ("ctxsum_segment_max_chars", 1000.0, 200000.0, int),
    "segment_max_exchanges": ("ctxsum_segment_max_exchanges", 1.0, 200.0, int),
    "segment_max_age": ("ctxsum_segment_max_age", 60.0, None, float),
    "segment_idle": ("ctxsum_segment_idle", 30.0, None, float),
    "segment_idle_min_chars": ("ctxsum_segment_idle_min_chars", 0.0, 200000.0, int),
    "exchange_max_chars": ("ctxsum_exchange_max_chars", 400.0, 30000.0, int),
    "jev_min_confidence": ("ctxsum_jev_min_confidence", 0.0, 1.0, float),
    "jev_max_chars": ("ctxsum_jev_max_chars", 400.0, 30000.0, int),
    # claunch-5cijd.4: the rolling budget (0: no limit) and Jev's share of it
    "budget_tokens": ("ctxsum_budget_tokens", 0.0, None, int),
    "budget_jev_share": ("ctxsum_budget_jev_share", 0.0, 1.0, float),
    # claunch-5cijd.6: seconds one summary call may take
    "llm_timeout": ("ctxsum_llm_timeout", ctxsum_store.LLM_TIMEOUT_MIN,
                    ctxsum_store.LLM_TIMEOUT_MAX, float),
    # stage 3 (ctxsum_tree.policy)
    "tree_prune_after": ("ctxsum_tree_prune_after", 0.0, None, float),
    "stack_max": ("ctxsum_stack_max", 1.0, 200.0, int),
    "tree_bundle_min_interval": ("ctxsum_tree_bundle_min_interval", 0.0, None, float),
    "tree_topic_ratio": ("ctxsum_tree_topic_ratio", 1.0, 1000000.0, float),
    "tree_topic_candidates": ("ctxsum_tree_topic_candidates", 0.0, 100.0, int),
}
_ENUMS = {
    "jev_boundary": ("ctxsum_jev_boundary", BOUNDARIES),
    "summary_length": ("ctxsum_summary_length", tuple(LENGTHS)),
    "scope": ("ctxsum_scope", SCOPES),
    "jev_openers": ("ctxsum_jev_openers", JEV_OPENERS),
    "backfill": ("ctxsum_backfill", BACKFILLS),
}

#: The name each PUT field is shown under in an error message.
_LABELS = {
    "enabled": "요약 생성", "segment_max_chars": "구간 최대 글자 수",
    "segment_max_exchanges": "구간 최대 교환 수", "segment_max_age": "구간 최대 시간(초)",
    "segment_idle": "구간 유휴 기준(초)", "segment_idle_min_chars": "유휴 닫기 최소 글자 수",
    "exchange_max_chars": "교환 최대 글자 수", "jev_min_confidence": "Jev 최소 확신도",
    "jev_max_chars": "Jev 입력 최대 글자 수", "budget_tokens": "24시간 예산(토큰)",
    "budget_jev_share": "Jev 예산 비율", "llm_timeout": "요약 호출 제한 시간(초)",
    "tree_prune_after": "트리 정리 기준(초)",
    "stack_max": "stack 최대 항목 수", "tree_bundle_min_interval": "묶음 요약 최소 간격(초)",
    "tree_topic_ratio": "주제 판정 비율", "tree_topic_candidates": "주제 후보 수",
    "jev_boundary": "Jev 경계", "summary_length": "요약 길이", "scope": "요약 범위",
    "jev_openers": "Jev 판정 대상", "backfill": "첫 읽기 범위",
    "scope_sessions": "대상 세션 목록", "jev_model": "Jev 모델", "llm_preset": "요약 LLM",
}


def _label(field: str) -> str:
    return f"{_LABELS.get(field, field)}({field})"


def _error(message: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message}, status=status)


def targets(manager, ledger: ctxsum_store.Ledger, pol: Dict[str, Any]) -> Dict[str, Any]:
    """How many live sessions the clock would summarize under ``ctxsum_scope``
    now (claunch-5cijd.8: shown beside the switch). Under ``user_origin`` a
    session is counted once a person's exchange is on file; ``pending`` are
    the live sessions it has not read yet, which may still come in."""
    live: List[str] = []
    for session in (manager.list() if manager is not None else ()):
        try:
            if session.status() != STATUS_EXITED:
                live.append(session.sdef.name)
        except Exception:
            continue
    out: Dict[str, Any] = {"scope": pol["scope"], "live": len(live), "pending": 0}
    if pol["scope"] == SCOPE_LISTED:
        listed = set(pol["scope_sessions"])
        out["sessions"] = sum(1 for n in live if n in listed)
    elif pol["scope"] == SCOPE_USER:
        known = {c["session"] for c in ledger.cursors()}
        out["sessions"] = sum(1 for n in live if ledger.has_opener(n, "user"))
        out["pending"] = sum(1 for n in live if n not in known)
    else:
        out["sessions"] = len(live)
    return out


async def h_get(request: web.Request) -> web.Response:
    summarizer: Summarizer = request.app["ctxsum"]
    try:
        settings = await asyncio.to_thread(settings_view)
        cursors = await asyncio.to_thread(summarizer.ledger.cursors)
        cfg = await asyncio.to_thread(store.daemon_config)
        budget = await asyncio.to_thread(summarizer.ledger.budget, cfg)
        target = await asyncio.to_thread(
            targets, request.app.get("manager"), summarizer.ledger, policy(cfg))
        enabled_at = await asyncio.to_thread(summarizer.ledger.state, ENABLED_AT_KEY)
    except (store.StoreError, ctxsum_store.LedgerError) as exc:
        return _error(str(exc), 500)
    settings = {**settings, "enabled_at": enabled_at}
    return web.json_response({"settings": settings, "sessions": cursors, "budget": budget,
                              "targets": target})


def parse_settings(body: Any, preset_ids: Sequence[str]) -> Tuple[List[Tuple[str, Any]], str]:
    """``(writes, error)`` for a PUT body: the ``daemon`` keys to set and
    their values, or the first field that cannot be taken, said as a Korean
    sentence the settings area shows as it is (claunch-5cijd.8). Only
    ``ctxsum_*`` keys and ``jev_model_ctxsum`` are ever written. Nothing is
    written when any field is refused."""
    if not isinstance(body, dict):
        return [], "요청 본문은 JSON 객체여야 합니다."
    writes: List[Tuple[str, Any]] = []
    if "enabled" in body:
        if not isinstance(body["enabled"], bool):
            return [], f"{_label('enabled')}은 true 또는 false여야 합니다."
        writes.append((FEATURE, body["enabled"]))
    for field, (key, low, high, cast) in _NUMBERS.items():
        if field not in body:
            continue
        raw = body[field]
        try:
            if isinstance(raw, bool):
                raise TypeError
            value = float(raw)
        except (TypeError, ValueError):
            return [], f"{_label(field)}은 숫자여야 합니다."
        if value != value or value < low or (high is not None and value > high):
            span = (f"{low:g} 이상 {high:g} 이하" if high is not None
                    else f"{low:g} 이상")
            return [], f"{_label(field)}은 {span}의 값이어야 합니다."
        writes.append((key, cast(value)))
    for field, (key, allowed) in _ENUMS.items():
        if field not in body:
            continue
        if body[field] not in allowed:
            return [], f"{_label(field)}은 {', '.join(allowed)} 가운데 하나여야 합니다."
        writes.append((key, body[field]))
    if "scope_sessions" in body:
        value = body["scope_sessions"]
        if not isinstance(value, list) or not all(isinstance(n, str) for n in value):
            return [], f"{_label('scope_sessions')}은 세션 이름의 목록이어야 합니다."
        writes.append(("ctxsum_scope_sessions",
                       sorted({n.strip() for n in value if n.strip()})))
    if "jev_model" in body:
        value = body["jev_model"]
        if value is not None and not isinstance(value, str):
            return [], f"{_label('jev_model')}은 문자열이어야 합니다."
        writes.append(("jev_model_" + FEATURE, (value or "").strip() or None))
    if "llm_preset" in body:
        value = body["llm_preset"]
        if value is not None and not isinstance(value, str):
            return [], f"{_label('llm_preset')}은 문자열이어야 합니다."
        value = (value or "").strip()
        if value and value not in preset_ids:
            return [], (f"{_label('llm_preset')} '{value}'은 저장된 LLM preset이 아닙니다. "
                        "설정 페이지의 LLM 카드에서 preset을 먼저 저장하세요.")
        writes.append(("ctxsum_llm_preset", value or None))
    return writes, ""


async def h_put(request: web.Request) -> web.Response:
    """Partial update: only the fields sent change. All of them are checked
    before any is written, and they are written in one load and save of the
    config file (:func:`store.update`), so a page that edits the file through
    ``/api/config/doc`` with an older ``base_hash`` is refused with 409
    rather than overwriting these."""
    try:
        body = await request.json()
    except (ValueError, UnicodeError):
        body = None
    try:
        preset_ids = [p["id"] for p in await asyncio.to_thread(briefing.presets)]
    except store.StoreError as exc:
        return _error(str(exc), 500)
    writes, error = parse_settings(body, preset_ids)
    if error:
        return _error(error)

    def mutate(doc: dict) -> None:
        block = doc.get("daemon")
        if not isinstance(block, dict):
            block = {}
            doc["daemon"] = block
        for key, value in writes:
            if value is None:
                block.pop(key, None)
            else:
                block[key] = value
        if not block:
            doc.pop("daemon", None)

    summarizer: Summarizer = request.app["ctxsum"]
    try:
        was_on = bool((await asyncio.to_thread(store.daemon_config)).get(FEATURE))
        if writes:
            await asyncio.to_thread(store.update, mutate)
        turned = dict(writes).get(FEATURE)
        if turned is True and not was_on:
            # "only what comes after now" is measured from this moment
            await asyncio.to_thread(summarizer.ledger.set_state, ENABLED_AT_KEY,
                                    time.time(), time.time())
        elif turned is False:
            await asyncio.to_thread(summarizer.ledger.delete_state, ENABLED_AT_KEY)
        return web.json_response({"settings": await asyncio.to_thread(settings_view)})
    except (store.StoreError, OSError, ctxsum_store.LedgerError) as exc:
        return _error(str(exc), 500)


async def h_session(request: web.Request) -> web.Response:
    summarizer: Summarizer = request.app["ctxsum"]
    view = await asyncio.to_thread(summarizer.session_view, request.match_info["name"])
    return web.json_response(view)


async def h_segment(request: web.Request) -> web.Response:
    summarizer: Summarizer = request.app["ctxsum"]
    try:
        segment_id = int(request.match_info["segment"])
    except ValueError:
        return _error("segment id must be a number")
    view = await asyncio.to_thread(
        summarizer.segment_view, request.match_info["name"], segment_id)
    if view is None:
        return _error("no such segment", 404)
    return web.json_response(view)


async def h_events(request: web.Request) -> web.Response:
    """The session's events, oldest first: ``kind`` filters by kind,
    ``unanswered=1`` keeps the questions nobody has answered, ``limit`` takes
    the newest (default 200, at most 1000)."""
    summarizer: Summarizer = request.app["ctxsum"]
    kind = request.query.get("kind") or None
    if kind and kind not in ctxsum_store.EVENT_KINDS:
        return _error("'kind' must be one of " + ", ".join(ctxsum_store.EVENT_KINDS))
    try:
        limit = max(1, min(int(request.query.get("limit") or 200), 1000))
    except ValueError:
        return _error("'limit' must be a number")
    unanswered = (request.query.get("unanswered") or "").lower() in ("1", "true", "yes")
    view = await asyncio.to_thread(
        summarizer.events_view, request.match_info["name"], kind=kind,
        unanswered=unanswered, limit=limit)
    return web.json_response(view)


async def h_judgments(request: web.Request) -> web.Response:
    summarizer: Summarizer = request.app["ctxsum"]
    try:
        limit = max(1, min(int(request.query.get("limit") or 50), 500))
    except ValueError:
        return _error("'limit' must be a number")
    rows = await asyncio.to_thread(
        summarizer.ledger.judgments, request.match_info["name"], limit)
    return web.json_response({"session": request.match_info["name"], "judgments": rows})


async def h_refresh(request: web.Request) -> web.Response:
    """One pass now, whether or not the feature is on. ``{"close": true}``
    also closes the open segment and summarizes it."""
    summarizer: Summarizer = request.app["ctxsum"]
    name = request.match_info["name"]
    try:
        body = await request.json() if request.can_read_body else {}
    except (ValueError, UnicodeError):
        return _error("body must be a JSON object")
    if not isinstance(body, dict):
        return _error("body must be a JSON object")
    try:
        session = request.app["manager"].get(name)
    except Exception:
        return _error(f"no session {name!r}", 404)
    try:
        status = session.status()
    except Exception:
        status = None
    result = await summarizer.process(
        name, session.sdef, turn_ended=status != STATUS_BUSY,
        close=bool(body.get("close")), scoped=False)
    return web.json_response({"result": result,
                              **await asyncio.to_thread(summarizer.session_view, name)})


def install(app) -> None:
    """Routes plus the clock, started and stopped with the app. Needs
    ``app["manager"]``."""
    # The stores are looked up at each pass: their routes may be installed
    # after this one, and a daemon without one of them files no such events.
    summarizer = Summarizer(collector=ctxsum_events.Collector(
        threads=lambda: app.get("threads"), qa=lambda: app.get("qa"),
        plans=lambda: app.get("plans")))
    app["ctxsum"] = summarizer
    app.router.add_get("/api/ctxsum", h_get)
    app.router.add_put("/api/ctxsum", h_put)
    app.router.add_get("/api/ctxsum/sessions/{name}", h_session)
    app.router.add_get("/api/ctxsum/sessions/{name}/segments/{segment}", h_segment)
    app.router.add_get("/api/ctxsum/sessions/{name}/judgments", h_judgments)
    app.router.add_get("/api/ctxsum/sessions/{name}/events", h_events)
    app.router.add_post("/api/ctxsum/sessions/{name}/refresh", h_refresh)

    tree = ctxsum_tree.install(app, summarizer)
    clock = ContextSummaryClock(app["manager"], summarizer, tree=tree)
    app["ctxsum_clock"] = clock

    async def _start(_app) -> None:
        clock.start()

    async def _stop(_app) -> None:
        await clock.shutdown()

    app.on_startup.append(_start)
    app.on_shutdown.append(_stop)
