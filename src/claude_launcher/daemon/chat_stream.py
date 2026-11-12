"""A session's conversation as chat messages, read off the agent's own stream.

The chat mode is a second rendering of the stream a session already writes,
offered beside the terminal rather than in place of it. It is what orca calls
its terminal-backed chat: the agent keeps running in its PTY, and the chat
view is projected from the structured record the agent writes as it goes --
nothing is typed or scraped twice, and there is no second output channel.

Three layers, kept apart so a second provider is a new strategy and not a
rewrite:

1. **Reading** -- where the lines come from. Today that is the transcript
   jsonl on disk, through :mod:`transcript_view`'s byte-offset index (the HTML
   view's own reader). A daemon that owns the agent as a child would hand the
   stdout lines of ``--output-format stream-json`` to the same functions:
   :func:`assemble_lines` takes any iterable of lines.
2. **Interpreting** -- one :class:`ChatStreamStrategy` per provider turns one
   record of that provider's stream into normalized events
   (:class:`ChatEvent`). :class:`ClaudeStreamStrategy` reads Claude's
   transcript records and its stream-json lines, which share one shape
   (``{"type": "assistant", "message": {...}}``); stream-json adds ``system``,
   ``result`` and ``stream_event`` lines, of which ``result`` closes a turn
   and the token deltas of ``stream_event`` are ignored -- a message is the
   unit here, as the transcript has no deltas to offer.
3. **Assembling** -- :class:`ChatAssembler` folds the events into messages:
   a user turn, and an assistant turn made of text, thinking and tool cards,
   each tool call paired with its result by id (claude files the result as a
   user-role record of its own, which a chat reader does not want to see as
   the user speaking).

Nothing is dropped. Tool traffic and thinking stay in the messages, clipped
the way the HTML view clips them; hiding them is the page's filter, applied
when drawing, so switching the filter needs no refetch.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

from . import transcript_view
from .harness import CLAUDE_HARNESS

#: How many transcript records a chat read assembles by default, and the most
#: a caller may ask for. A record is one content block for claude, so a few
#: hundred is the last several turns.
RECORDS_DEFAULT = 300
RECORDS_MAX = 2000


# --------------------------------------------------------------------------- #
# events
# --------------------------------------------------------------------------- #
#: The event kinds a strategy may emit. ``turn_end`` closes the assistant
#: turn in progress (stream-json's ``result`` line); the rest carry content.
EVENT_KINDS = (
    "user_text",
    "assistant_text",
    "thinking",
    "tool_call",
    "tool_result",
    "turn_end",
)


@dataclass
class ChatEvent:
    """One normalized thing that happened on a provider's stream."""

    kind: str
    seq: int = -1
    ts: str = ""
    sidechain: bool = False
    text: str = ""
    name: str = ""
    call_id: str = ""
    error: bool = False
    clipped: bool = False
    full: Optional[int] = None
    meta: Dict[str, Any] = field(default_factory=dict)


class ChatStreamStrategy:
    """How one provider's stream is read. Subclass per provider.

    ``harnesses`` names the claunch harness ids the strategy serves.
    :meth:`events` turns one decoded record (a dict) into events, in order;
    a record that carries no conversation returns an empty list. Raising is
    not allowed -- a record the strategy does not understand is skipped.
    """

    name = "base"
    harnesses: tuple = ()

    def events(self, doc: Dict[str, Any], seq: int = -1) -> List[ChatEvent]:
        raise NotImplementedError


class ClaudeStreamStrategy(ChatStreamStrategy):
    """Claude Code: transcript jsonl records and ``stream-json`` lines."""

    name = "claude"
    harnesses = (CLAUDE_HARNESS,)

    def events(self, doc: Dict[str, Any], seq: int = -1) -> List[ChatEvent]:
        if not isinstance(doc, dict):
            return []
        kind = doc.get("type")
        ts = str(doc.get("timestamp") or "")
        if kind == "result":
            return [ChatEvent(
                "turn_end", seq=seq, ts=ts, error=bool(doc.get("is_error")),
                meta={k: doc.get(k) for k in ("duration_ms", "num_turns",
                                                  "total_cost_usd")
                      if doc.get(k) is not None},
            )]
        if kind not in ("user", "assistant"):
            # system/init, stream_event deltas, summaries, queue operations:
            # bookkeeping or sub-message granularity, not chat content.
            return []
        msg = doc.get("message")
        if not isinstance(msg, dict):
            return []
        role = msg.get("role") or kind
        side = bool(doc.get("isSidechain"))
        out: List[ChatEvent] = []
        # The HTML view's flattening, clip included: one rule for what a
        # block reads as, shared by both views.
        for block in transcript_view._blocks(msg.get("content")):
            btype = block.get("type")
            common = dict(seq=seq, ts=ts, sidechain=side)
            if btype == "text":
                if role == "assistant":
                    out.append(ChatEvent("assistant_text", text=block["text"], **common))
                elif not doc.get("isMeta"):
                    out.append(ChatEvent("user_text", text=block["text"], **common))
            elif btype == "thinking":
                out.append(ChatEvent("thinking", text=block["text"], **common))
            elif btype == "tool_use":
                out.append(ChatEvent(
                    "tool_call", name=block.get("name") or "?",
                    call_id=block.get("id") or "", text=block.get("text") or "",
                    clipped=bool(block.get("clipped")), full=block.get("full"),
                    **common))
            elif btype == "tool_result":
                out.append(ChatEvent(
                    "tool_result", call_id=block.get("id") or "",
                    text=block.get("text") or "", error=bool(block.get("error")),
                    clipped=bool(block.get("clipped")), full=block.get("full"),
                    **common))
        return out


_REGISTRY: Dict[str, ChatStreamStrategy] = {}


def register(strategy: ChatStreamStrategy) -> ChatStreamStrategy:
    """Make ``strategy`` the reader of every harness it names."""
    for harness in strategy.harnesses:
        _REGISTRY[harness] = strategy
    return strategy


def strategy_for(harness: Optional[str]) -> Optional[ChatStreamStrategy]:
    """The strategy for a session's harness, or ``None`` when chat mode has
    none for it yet. A session record without a harness is claude's, the
    launcher's default."""
    return _REGISTRY.get(str(harness or CLAUDE_HARNESS))


def supported_harnesses() -> List[str]:
    return sorted(_REGISTRY)


register(ClaudeStreamStrategy())


# --------------------------------------------------------------------------- #
# assembly
# --------------------------------------------------------------------------- #
def _clip_doc(ev: ChatEvent) -> Dict[str, Any]:
    doc: Dict[str, Any] = {"text": ev.text, "clipped": ev.clipped}
    if ev.clipped and ev.full is not None:
        doc["full"] = ev.full
    return doc


class ChatAssembler:
    """Folds events into chat messages, oldest first.

    A message is ``{id, role, ts, seq, last_seq, sidechain, blocks}``. A user
    message holds text; an assistant message holds ``text``, ``thinking``
    and ``tool`` blocks, a tool block carrying its ``input`` and, once it
    arrives, its ``result``. Consecutive assistant events are one message
    until a user turn, a ``turn_end`` or a change of sidechain starts another.
    """

    def __init__(self) -> None:
        self.messages: List[Dict[str, Any]] = []
        self._open: Optional[Dict[str, Any]] = None
        self._tools: Dict[str, Dict[str, Any]] = {}

    def _start(self, role: str, ev: ChatEvent) -> Dict[str, Any]:
        msg = {
            "id": f"m{ev.seq if ev.seq >= 0 else len(self.messages)}-{len(self.messages)}",
            "role": role,
            "ts": ev.ts,
            "seq": ev.seq,
            "last_seq": ev.seq,
            "sidechain": ev.sidechain,
            "blocks": [],
        }
        self.messages.append(msg)
        return msg

    def _assistant(self, ev: ChatEvent) -> Dict[str, Any]:
        msg = self._open
        if msg is None or msg["sidechain"] != ev.sidechain:
            msg = self._open = self._start("assistant", ev)
        msg["last_seq"] = max(msg["last_seq"], ev.seq)
        return msg

    def feed(self, ev: ChatEvent) -> None:
        if ev.kind == "user_text":
            self._open = None
            msg = self._start("user", ev)
            msg["blocks"].append({"type": "text", "text": ev.text})
        elif ev.kind in ("assistant_text", "thinking"):
            btype = "text" if ev.kind == "assistant_text" else "thinking"
            self._assistant(ev)["blocks"].append({"type": btype, "text": ev.text})
        elif ev.kind == "tool_call":
            block = {"type": "tool", "name": ev.name, "id": ev.call_id,
                     "input": _clip_doc(ev), "result": None}
            self._assistant(ev)["blocks"].append(block)
            if ev.call_id:
                self._tools[ev.call_id] = block
        elif ev.kind == "tool_result":
            result = {**_clip_doc(ev), "error": ev.error}
            block = self._tools.get(ev.call_id) if ev.call_id else None
            if block is not None:
                block["result"] = result
                owner = self._open
                if owner is not None:
                    owner["last_seq"] = max(owner["last_seq"], ev.seq)
            else:
                # Its call is older than what was read: a card of its own,
                # marked so the page can say the call is out of the window.
                self._assistant(ev)["blocks"].append(
                    {"type": "tool", "name": "", "id": ev.call_id,
                     "input": None, "result": result, "orphan": True})
        elif ev.kind == "turn_end":
            if self._open is not None and ev.meta:
                self._open["end"] = dict(ev.meta, error=ev.error)
            self._open = None

    def feed_all(self, events: Iterable[ChatEvent]) -> "ChatAssembler":
        for ev in events:
            self.feed(ev)
        return self


def assemble_records(strategy: ChatStreamStrategy,
                     records: Iterable[tuple]) -> List[Dict[str, Any]]:
    """Messages from ``(seq, doc)`` pairs, through ``strategy``."""
    asm = ChatAssembler()
    for seq, doc in records:
        asm.feed_all(strategy.events(doc, seq))
    return asm.messages


def assemble_lines(strategy: ChatStreamStrategy,
                   lines: Iterable[Any]) -> List[Dict[str, Any]]:
    """Messages from raw stream lines (bytes or str), one JSON per line --
    the transcript jsonl, or a child's ``stream-json`` stdout. Blank and
    undecodable lines are skipped; ``seq`` is the line's position."""
    def decoded():
        for seq, raw in enumerate(lines):
            if not raw or not str(raw if isinstance(raw, str) else raw.decode(
                    "utf-8", "replace")).strip():
                continue
            try:
                doc = json.loads(raw)
            except ValueError:
                continue
            yield seq, doc
    return assemble_records(strategy, decoded())


# --------------------------------------------------------------------------- #
# reading a session
# --------------------------------------------------------------------------- #
def chat(name: str, sdef, *, limit: int = RECORDS_DEFAULT,
         known_total: Optional[int] = None) -> Dict[str, Any]:
    """The tail of a session's conversation as chat messages.

    ``limit`` is how many transcript records are read from the end.
    ``known_total`` is the record count the caller last saw: when the file
    has not grown past it the answer is ``unchanged`` and nothing is read,
    which is what keeps a 1.5-second poll cheap.
    """
    harness = str(getattr(sdef, "harness", None) or CLAUDE_HARNESS)
    strategy = strategy_for(harness)
    base = {"harness": harness, "supported": strategy is not None,
            "strategy": strategy.name if strategy else None}
    if strategy is None:
        return {**base, "messages": [], "total": 0, "has_more": False,
                "source": None,
                "reason": f"chat mode has no stream strategy for harness {harness!r} yet"}
    limit = max(1, min(int(limit or RECORDS_DEFAULT), RECORDS_MAX))
    source = transcript_view.source_of(sdef)
    if source is None:
        return {**base, "messages": [], "total": 0, "has_more": False,
                "source": None}
    offsets = transcript_view.refresh_index(name, source)
    total = len(offsets)
    if known_total is not None and int(known_total) == total:
        return {**base, "unchanged": True, "total": total, "source": str(source)}
    start = max(0, total - limit)

    def records():
        with source.open("rb") as fh:
            for seq in range(start, total):
                fh.seek(offsets[seq])
                try:
                    doc = json.loads(fh.readline())
                except ValueError:
                    continue
                yield seq, doc

    try:
        messages = assemble_records(strategy, records())
    except OSError:
        messages = []
    return {**base, "messages": messages, "total": total, "start": start,
            "has_more": start > 0, "source": str(source)}
