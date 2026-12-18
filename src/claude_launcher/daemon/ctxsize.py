"""Read one managed session's latest recorded context size.

Claude, Codex, Pi and dsh persist the required values in different JSONL
formats:

* Claude assistant entries split the input into fresh, cache-read, and
  cache-write token counts.  Their sum is the context sent for that turn.
* Codex ``token_count`` events carry ``last_token_usage`` for the latest model
  request and a separate cumulative ``total_token_usage``.  The former is the
  context reading.  Codex also records ``model_context_window``.
* Pi ``message`` entries whose ``message.role`` is ``assistant`` carry a
  ``usage`` block of ``input``, ``cacheRead``, ``cacheWrite`` and ``output``
  (camelCase, and ``input`` is the *uncached* part, so the three add up the
  way Claude's do).  The file is the one claunch pins with ``--session``
  (see ``daemon/harness.pi_session_file``); Pi records no context window.
* dsh (DeepSeek Harness) keeps each session in
  ``$DSH_HOME/sessions/--<project key>--/<encoded session id>/session.v4.jsonl.zstd``.
  ``assistant/message`` events carry disjoint ``usage`` counts
  (``inputTokens``, ``cacheReadTokens``, ``cacheWriteTokens``, ``outputTokens``);
  the input side is their sum.  ``request/header`` and ``model/selection``
  record the model and optional ``reasoningEffort`` for the request.

The result is normalized for the daemon API and dashboard as ``tokens``, the
three input components, output tokens, model, and timestamp.  Codex readings
also carry ``model_context_window``.  Claude readings can carry the configured
``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` as ``compact_window``.

Each harness also records the reasoning effort its request ran at, in a place
of its own -- Claude on the ``api-request`` line before the turn, Pi in the
``thinking_level_change`` header entry, Codex inside the same
``turn_context`` that names the model.  Where the harness recorded one the
reading carries it as ``effort``; where it did not the key is absent rather
than filled from the launcher's configuration, because ``/effort`` (claude)
and ``/thinking`` (pi) can change it after the launch and a configuration
value would then name something the session is not running.

The reading is the latest value persisted by the harness.  During an active
answer it can therefore describe the preceding model request.  A session with
no recorded request returns ``None``.  Harnesses without a supported transcript
format also return ``None``.

Claude sidechain entries are skipped because their usage belongs to the
subagent conversation.  Codex subagents use separate rollout files and are
selected by their own conversation ids.  Pi subagents write their own session
files under the same home, never into the parent's.

The same transcripts also answer how many tool calls the session made
lately (:func:`tool_calls_for_session`): the rail grades a busy session's dot
by it alongside the screen's own movement, because a turn running tool after
tool can repaint very little of the screen.

Subscription quota reporting is implemented by :mod:`claude_launcher.usage`.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

try:
    from compression import zstd as _zstd
except ImportError:  # pragma: no cover - Python < 3.14 has no stdlib zstd
    _zstd = None

from .. import harnesses as harness_registry
from .. import auto_compact as auto_compact_mod
from .. import compact_range as compact_range_mod
from .. import dsh_provider, lineage, providers, transcripts
from .. import profile as profile_mod
from . import codex_sessions
from .briefing import locate_transcript
from .harness import CLAUDE_HARNESS, PI_HARNESS, pi_session_file

CODEX_HARNESS = "codex"

#: How much of the file's end is read looking for the newest usage record.
#: One record is small, but the lines before it are tool results and can be
#: large, so the read starts small and widens rather than paying for the worst
#: case on every poll.
FIRST_CHUNK = 64 * 1024
MAX_TAIL = 1024 * 1024

#: How much further back of a found reading the effort is looked for. The
#: record that carries it sits immediately before the turn it produced, but a
#: 64 KiB window can begin in the middle of that line and drop it (the read
#: discards a partial first line); one widening is enough for it. The cap
#: matters for a harness version that writes no such record at all -- without
#: it every poll of such a session would read the whole ``MAX_TAIL`` looking
#: for something that is not there.
EFFORT_LOOKBACK = 256 * 1024

#: How long a *failed* lookup is remembered. Both Claude's fallback locator
#: and Codex's rollout locator can scan multiple files. The miss must expire
#: so a session that records its first request later does not stay blank.
MISS_TTL = 15.0

#: path -> (mtime, size, reading). The file's identity is what would change
#: the answer, so an unchanged file costs one stat and nothing else. A daemon
#: restart empties it, which is fine: the next poll reads again.
_reads: Dict[str, Tuple[float, int, Optional[dict]]] = {}

#: How far back :func:`tool_calls_for_session` counts, in seconds. Five
#: minutes of 60 real Claude transcripts on this machine (2083 windows in
#: which the session answered at least once, 2026-09-23): median 7 calls,
#: p25 3, p75 15, p90 22. A shorter window reads zero between two slow tools.
TOOL_WINDOW = 300.0

#: path -> the tool-call times read from it and where the read stopped. The
#: times are kept rather than a count because the count depends on the moment
#: it is asked, and the file's identity is what would change the answer, so an
#: unchanged file costs one stat and nothing else (claunch-0ephi.22: a session
#: that kept writing had its whole tail re-read -- up to ``MAX_TAIL`` bytes,
#: every line decoded -- on every poll; now only the appended bytes are).
#:
#: The premise the offset rests on: a transcript is append-only while it lives
#: under one path. Claude Code appends to it, and this launcher never rewrites
#: one -- :mod:`claude_launcher.transcripts` moves the file, which changes the
#: path (and the inode) rather than the bytes before the offset. A rewrite that
#: kept the size is already handled: only a *larger* size takes the append path,
#: so a same-size rewrite is read from the tail. A rewrite that grew the file in
#: place would be misread as an append; no such writer is known (probed
#: 2026-12-02 over live transcripts: 7 files grew, none changed its prefix).
class _ToolRead:
    __slots__ = ("ident", "sig", "offset", "calls", "pending", "times")

    def __init__(self, ident: Tuple[int, int], sig: Tuple[int, int],
                 offset: int, calls: List[dict],
                 pending: Dict[str, dict]) -> None:
        self.ident = ident      # (st_dev, st_ino): a replaced file is re-read
        self.sig = sig          # (st_mtime_ns, st_size): unchanged -> the cache
        self.offset = offset    # bytes read so far, ending on a whole line
        # Chronological tool calls, each {"at": epoch seconds, "ms": ms or
        # None while the call has not returned, "id": the harness call id}.
        # Kept list; readers must not change it.
        self.calls = calls
        self.pending = pending  # call id -> the unfinished call dict
        self.times = [c["at"] for c in reversed(calls)]


_tool_reads: Dict[str, _ToolRead] = {}

#: Serializes the cache's lookups and publishes, not the file reads behind
#: them. Two callers already share this cache across threads (the rail's worker
#: and the queues worker), and the read is the expensive part, so holding the
#: lock across it made one worker wait on another's whole read. A cached state
#: is absolute -- the offset it read to and the times it holds -- so two readers
#: that parse the same appended bytes publish the same answer, and a publish
#: never moves a cached entry backwards (claunch-0ephi.22.2).
_tool_reads_lock = threading.Lock()

#: (harness, profile, conversation, cwd) -> (path or None, lookup time).
_located: Dict[Tuple[str, str, str, str], Tuple[Optional[Path], float]] = {}

#: The env var claude reads its auto-compact threshold from. The launcher
#: sets it per profile (see template.py) and the dashboard draws it as the
#: tick on each row's context gauge — the point the conversation compacts at,
#: which is what "how full" is actually measured against.
COMPACT_WINDOW_ENV = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"

#: Claude's own switches for compaction (see :mod:`claude_launcher.auto_compact`).
auto_compact_off = auto_compact_mod.auto_compact_off

#: The gauge's fixed 0-1M domain (app.js CTX_DOMAIN): the chart's top for a
#: Claude session whose spec declares no window.
SERIES_DOMAIN = 1_000_000

#: How long a resolved window is trusted before the profile chain and the
#: provider registry are consulted again. Resolution reads the config store,
#: which is a file — fine once, a waste on every poll of every session.
WINDOW_TTL = 15.0

#: (profile, borrow, null_token) -> (window or None, when it was resolved).
_windows: Dict[Tuple[str, str, bool], Tuple[Optional[int], float]] = {}

#: (profile, borrow) -> (the spec's context_window or None, when it was
#: resolved) -- :func:`declared_context_window`, held for ``WINDOW_TTL`` too.
_declared: Dict[Tuple[str, str], Tuple[Optional[int], float]] = {}


def forget() -> None:
    """Drop the caches. For tests, and for anything that moves a transcript."""
    _reads.clear()
    _tool_reads.clear()
    _located.clear()
    _windows.clear()
    _declared.clear()
    codex_sessions.forget()
    transcripts.forget()


def _int(value) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def usage_of(entry: dict) -> Optional[dict]:
    """The context reading in one jsonl entry, or ``None`` if it holds none.

    An entry qualifies when it is an assistant turn of *this* conversation
    (not a subagent's) carrying a usage block with an input side to it.
    """
    if not isinstance(entry, dict) or entry.get("type") != "assistant":
        return None
    if entry.get("isSidechain"):
        return None
    msg = entry.get("message")
    if not isinstance(msg, dict):
        return None
    usage = msg.get("usage")
    if not isinstance(usage, dict):
        return None
    fresh = _int(usage.get("input_tokens"))
    cache_read = _int(usage.get("cache_read_input_tokens"))
    cache_write = _int(usage.get("cache_creation_input_tokens"))
    total = fresh + cache_read + cache_write
    if not total:
        # A turn reporting no input at all is not a reading of anything — an
        # interrupted or malformed record, not a conversation of size zero.
        return None
    return {
        "tokens": total,
        "input": fresh,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "output": _int(usage.get("output_tokens")),
        "model": str(msg.get("model") or "") or None,
        "at": str(entry.get("timestamp") or "") or None,
    }


def claude_effort_of(entry: dict) -> Optional[str]:
    """The reasoning effort one Claude ``api-request`` entry ran at, or ``None``.

    Claude Code writes an ``api-request`` line for each turn it sends, right
    before the assistant entries that turn produced, and records the effort
    there as ``params.output_config.effort``. That is the value the session
    actually used -- the profile's settings and the launcher's own arguments
    are what it was *started* with, and ``/effort`` can change it mid-session
    (measured on 2026-10-21: session s1242's request says ``low`` while its
    profile's ``settings.json`` says ``effortLevel: medium``).

    Not every claude version writes these lines; the ones that do not report
    no effort rather than a default.
    """
    if not isinstance(entry, dict) or entry.get("type") != "api-request":
        return None
    params = entry.get("params")
    if not isinstance(params, dict):
        return None
    output = params.get("output_config")
    if not isinstance(output, dict):
        return None
    return str(output.get("effort") or "").strip() or None


def claude_effort_stop(entry: dict) -> bool:
    """Whether this entry starts a turn older than the reading being read.

    The scan runs backwards, so an ``api-request`` met after passing a user
    entry belongs to an *earlier* turn: pairing it with the reading would
    report the previous turn's effort as this one's. A user entry closes the
    search for that reading.
    """
    return isinstance(entry, dict) and entry.get("type") == "user"


def pi_effort_of(entry: dict) -> Optional[str]:
    """The thinking level a Pi ``thinking_level_change`` entry records.

    Pi writes one when the level changes, and ``off`` is a level of its own
    (thinking disabled) rather than an absence -- it is reported as such.
    """
    if not isinstance(entry, dict) or entry.get("type") != "thinking_level_change":
        return None
    return str(entry.get("thinkingLevel") or "").strip() or None


def codex_effort_of(entry: dict) -> Optional[str]:
    """The reasoning effort a Codex ``turn_context`` entry records, if any.

    Codex carries it inside the collaboration-mode settings of the turn it
    belongs to. Measured on 2026-10-21 over the rollouts the daemon actually
    reads (``~/.claude-launcher/profiles/*/codex/**/rollout-*.jsonl``): 133 of
    137 files carry a value (medium 1167, high 287, ``null`` 99 turn
    contexts), so a codex row normally *does* have an effort to show. Where
    codex recorded ``null`` -- and in the four older files that record
    nothing -- this reports no effort rather than inventing one from the
    launcher's config.
    """
    if not isinstance(entry, dict) or entry.get("type") != "turn_context":
        return None
    payload = entry.get("payload")
    if not isinstance(payload, dict):
        return None
    mode = payload.get("collaboration_mode")
    if not isinstance(mode, dict):
        return None
    settings = mode.get("settings")
    if not isinstance(settings, dict):
        return None
    return str(settings.get("reasoning_effort") or "").strip() or None


def codex_usage_of(entry: dict) -> Optional[dict]:
    """Normalize one Codex ``token_count`` rollout entry.

    ``total_token_usage`` accumulates across the conversation.  Context size
    comes from ``last_token_usage.input_tokens``; cached and cache-write input
    counts are subsets of that value in Codex's token-usage schema.
    """
    if not isinstance(entry, dict) or entry.get("type") != "event_msg":
        return None
    payload = entry.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "token_count":
        return None
    info = payload.get("info")
    if not isinstance(info, dict):
        return None
    last = info.get("last_token_usage")
    if not isinstance(last, dict):
        return None

    input_total = _int(last.get("input_tokens"))
    if not input_total:
        return None
    cache_read = min(input_total, _int(last.get("cached_input_tokens")))
    cache_write = min(
        input_total - cache_read,
        _int(last.get("cache_write_input_tokens")),
    )
    reading = {
        "tokens": input_total,
        "input": input_total - cache_read - cache_write,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "output": _int(last.get("output_tokens")),
        "model": None,
        "at": str(entry.get("timestamp") or "") or None,
    }
    window = _window_value(info.get("model_context_window"))
    if window:
        reading["model_context_window"] = window
    return reading


def codex_model_of(entry: dict) -> Optional[str]:
    """Return the model selected by one Codex ``turn_context`` entry."""
    if not isinstance(entry, dict) or entry.get("type") != "turn_context":
        return None
    payload = entry.get("payload")
    if not isinstance(payload, dict):
        return None
    return str(payload.get("model") or "").strip() or None


def pi_usage_of(entry: dict) -> Optional[dict]:
    """Normalize one Pi session ``message`` entry, or ``None``.

    Only an assistant message with a usage block whose input side is not
    empty is a reading.  Pi writes ``input`` as the uncached portion and
    ``cacheRead``/``cacheWrite`` beside it (``totalTokens`` is their sum plus
    ``output``), so the context sent is the three added -- the same arithmetic
    as Claude's, under different names.  User messages, tool results and
    session bookkeeping (``session``, ``model_change``, ``compaction``) carry
    no usage and are skipped.
    """
    if not isinstance(entry, dict) or entry.get("type") != "message":
        return None
    msg = entry.get("message")
    if not isinstance(msg, dict) or msg.get("role") != "assistant":
        return None
    usage = msg.get("usage")
    if not isinstance(usage, dict):
        return None
    fresh = _int(usage.get("input"))
    cache_read = _int(usage.get("cacheRead"))
    cache_write = _int(usage.get("cacheWrite"))
    total = fresh + cache_read + cache_write
    if not total:
        return None
    return {
        "tokens": total,
        "input": fresh,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "output": _int(usage.get("output")),
        "model": str(msg.get("model") or "") or None,
        "at": str(entry.get("timestamp") or "") or None,
    }


def _dsh_at(entry: dict) -> Optional[str]:
    """A dsh event's ``time`` (epoch milliseconds) as an ISO timestamp."""
    raw = entry.get("time")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        when = datetime.fromtimestamp(float(raw) / 1000.0, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return when.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def dsh_usage_of(entry: dict) -> Optional[dict]:
    """Normalize one dsh ``assistant/message`` event, or ``None``.

    dsh's ``TokenUsage`` counts are disjoint: ``inputTokens`` is the uncached
    input and ``cacheReadTokens``/``cacheWriteTokens`` are reported beside it,
    so the context sent is their sum (``reasoningTokens`` is already part of
    ``outputTokens``).  User messages, tool results and bookkeeping events
    carry no usage and are skipped.
    """
    if not isinstance(entry, dict) or entry.get("type") != "assistant/message":
        return None
    data = entry.get("data")
    if not isinstance(data, dict):
        return None
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return None
    fresh = _int(usage.get("inputTokens"))
    cache_read = _int(usage.get("cacheReadTokens"))
    cache_write = _int(usage.get("cacheWriteTokens"))
    total = fresh + cache_read + cache_write
    if not total:
        return None
    msg = data.get("message")
    source = msg.get("source") if isinstance(msg, dict) else None
    model = None
    if isinstance(source, dict):
        model = str(source.get("model") or "").strip() or None
    if model is None and isinstance(msg, dict):
        model = str(msg.get("model") or "").strip() or None
    return {
        "tokens": total,
        "input": fresh,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "output": _int(usage.get("outputTokens")),
        "model": model,
        "at": _dsh_at(entry),
    }


def _dsh_config_fields(config: dict) -> Optional[dict]:
    model = str(config.get("model") or "").strip() or None
    effort = str(config.get("reasoningEffort") or "").strip() or None
    if model is None and effort is None:
        return None
    return {"model": model, "effort": effort}


def dsh_request_config(entry: dict) -> Optional[dict]:
    """The model/effort carried by a dsh ``request/header`` or ``model/selection``.

    ``request/header`` logs the full call config before a request is sent, so
    the latest snapshot before an ``assistant/message`` is the request that
    produced it.  ``model/selection`` records a complete selection change and
    is the fallback when no header precedes the reading.  dsh omits an effort
    the adapter defaulted, so ``effort`` is ``None`` then rather than invented.
    """
    if not isinstance(entry, dict):
        return None
    kind = entry.get("type")
    data = entry.get("data")
    if not isinstance(data, dict):
        return None
    if kind == "request/header":
        header = data.get("header")
        config = header.get("config") if isinstance(header, dict) else None
        if not isinstance(config, dict):
            return None
        return _dsh_config_fields(config)
    if kind == "model/selection":
        return _dsh_config_fields(data)
    return None


def dsh_model_of(entry: dict) -> Optional[str]:
    """The model recorded by one dsh request config event, or ``None``."""
    config = dsh_request_config(entry)
    return config.get("model") if config else None


def dsh_effort_of(entry: dict) -> Optional[str]:
    """The reasoning effort recorded by one dsh request config event, or ``None``."""
    config = dsh_request_config(entry)
    return config.get("effort") if config else None


def _dsh_text(path: Path) -> Optional[str]:
    """Decode a dsh JSONL log (zstd or plain) to text, or ``None`` when unreadable."""
    try:
        blob = path.read_bytes()
    except OSError:
        return None
    if path.name.endswith(".zstd"):
        if _zstd is None:
            return None
        try:
            blob = _zstd.decompress(blob)
        except Exception:  # noqa: BLE001 - a corrupt frame is an unreadable log
            return None
    return blob.decode("utf-8", errors="replace")


def read_dsh_tail(path: Path) -> Optional[dict]:
    """The newest dsh context reading in ``path``, or ``None``.

    dsh writes one event per line inside a zstd-compressed JSONL generation.
    The scan runs backwards to the newest ``assistant/message`` that carries
    usage, then continues backwards to the nearest request config
    (``request/header`` or ``model/selection``) that preceded it, pairing the
    model and effort with that request the way Codex pairs a ``turn_context``.
    A log that cannot be decompressed or parsed as JSONL yields ``None``.
    """
    text = _dsh_text(path)
    if text is None:
        return None
    reading = None
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if reading is None:
            reading = dsh_usage_of(entry)
            continue
        config = dsh_request_config(entry)
        if config is None:
            continue
        if config.get("model"):
            reading["model"] = config["model"]
        if config.get("effort"):
            reading["effort"] = config["effort"]
        return reading
    return reading


def read_tail(path: Path, usage=usage_of, effort_of=None,
              effort_stop=None) -> Optional[dict]:
    """The newest context reading in ``path``, or ``None``.

    ``usage`` is the per-entry normalizer -- Claude's by default, Pi's for a
    Pi session file; both formats are one reading per line, so the same
    reverse scan serves them.

    Reads from the end and widens until a reading is found or ``MAX_TAIL`` is
    spent. Giving up is the honest answer: a session whose last megabyte holds
    no assistant turn is one this module cannot speak for.

    ``effort_of`` is the per-entry extractor for the reasoning effort that
    reading ran at (``claude_effort_of`` here), and ``effort_stop`` says an
    entry is old enough that the effort it would carry belongs to a previous
    turn. Both are optional: without ``effort_of`` this is exactly the scan
    it always was. With one, the scan continues past a found reading (its
    record sits *before* the turn it produced) but only within
    ``EFFORT_LOOKBACK`` of the file's end -- a harness version that writes no
    such record must not turn every poll into a ``MAX_TAIL`` read.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return None
    window = FIRST_CHUNK
    while True:
        try:
            with path.open("rb") as fh:
                fh.seek(max(0, size - window))
                blob = fh.read()
        except OSError:
            return None
        lines = blob.decode("utf-8", errors="replace").splitlines()
        if size > window and lines:
            lines = lines[1:]          # the read began mid-line
        reading = None
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if reading is None:
                reading = usage(entry)
                if reading is not None and effort_of is None:
                    return reading
                continue
            if effort_stop is not None and effort_stop(entry):
                break
            value = effort_of(entry)
            if value:
                reading["effort"] = value
                return reading
        if window >= size or window >= MAX_TAIL:
            return reading
        if reading is not None and window >= EFFORT_LOOKBACK:
            return reading
        window = min(window * 4, MAX_TAIL)


def read_pi_tail(path: Path) -> Optional[dict]:
    """The newest Pi context reading in ``path``, or ``None``.

    Pi records its thinking level once, in the session header entries at the
    top of the file (``thinking_level_change``; measured across the 310
    session files on this machine, 2026-10-21: exactly one per file, at the
    same offset). A reverse scan from the end would therefore have to read
    the whole file to find it, so it is read from the head instead. A level
    changed *later* in a session would not be seen; nothing pi writes today
    can change it.
    """
    reading = read_tail(path, pi_usage_of)
    if reading is None:
        return None
    effort = _pi_thinking_level(path)
    if effort:
        reading["effort"] = effort
    return reading


def _pi_thinking_level(path: Path) -> Optional[str]:
    """The thinking level named by Pi's header entries, or ``None``.

    Only the first ``FIRST_CHUNK`` bytes are read. The entry is one line near
    the top of a file whose later lines are whole messages, so the head is a
    fixed cost regardless of how long the conversation got; if it is not in
    there, this version of pi does not record one.
    """
    try:
        with path.open("rb") as fh:
            blob = fh.read(FIRST_CHUNK)
    except OSError:
        return None
    for line in blob.decode("utf-8", errors="replace").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        level = pi_effort_of(entry)
        if level:
            return level
    return None


def _codex_context_before(path: Path, end: int) -> Optional[dict]:
    """Find the closest ``turn_context`` before a newline boundary.

    A turn can contain megabytes of tool output between its model and usage.
    Only turn-context lines need decoding here; usage remains bounded by
    ``MAX_TAIL``.
    """
    pending = []
    try:
        with path.open("rb") as fh:
            while end > 0:
                start = max(0, end - FIRST_CHUNK)
                fh.seek(start)
                block = fh.read(end - start)
                lines = block.split(b"\n")
                if len(lines) == 1 and start:
                    # Avoid copying a large tool-result line on every chunk.
                    pending.append(block)
                    end = start
                    continue
                lines[-1] += b"".join(reversed(pending))
                pending = [lines.pop(0)] if start else []
                for line in reversed(lines):
                    if b'"turn_context"' not in line:
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if codex_model_of(entry):
                        return entry
                end = start
    except OSError:
        return None
    return None


def read_codex_tail(path: Path) -> Optional[dict]:
    """Return the newest Codex context reading in ``path``.

    The closest preceding ``turn_context`` supplies the model for the model
    request represented by the selected ``token_count``.  A newer
    ``turn_context`` can already exist when the next turn has started, so
    model entries encountered before the token event during the reverse scan
    are deliberately ignored.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return None
    window = FIRST_CHUNK
    while True:
        try:
            with path.open("rb") as fh:
                fh.seek(max(0, size - window))
                blob = fh.read()
        except OSError:
            return None
        lines = blob.decode("utf-8", errors="replace").splitlines()
        if size > window and lines:
            lines = lines[1:]
        reading = None
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if reading is None:
                reading = codex_usage_of(entry)
                continue
            model = codex_model_of(entry)
            if model:
                reading["model"] = model
                # The effort, when codex recorded one, belongs to the same
                # turn_context as the model: the reading and its effort are
                # selected together or not at all.
                effort = codex_effort_of(entry)
                if effort:
                    reading["effort"] = effort
                return reading
        if window >= size or window >= MAX_TAIL:
            if reading is not None and size > window:
                # The first partial line was discarded above. Include that
                # entire line in the older scan, in case it is turn_context.
                boundary = size - window + blob.find(b"\n") + 1
                context = _codex_context_before(path, boundary)
                if context is not None:
                    reading["model"] = codex_model_of(context)
                    effort = codex_effort_of(context)
                    if effort:
                        reading["effort"] = effort
            return reading
        window = min(window * 4, MAX_TAIL)


def _entry_time(entry: dict) -> Optional[float]:
    """The entry's top-level ``timestamp`` as epoch seconds, or ``None``.

    Claude, Codex and Pi all stamp every line with an ISO-8601 time there.
    """
    raw = entry.get("timestamp")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _tool_entry_events(entry: dict) -> Tuple[List[Optional[str]], List[str]]:
    """The tool call starts and finishes one transcript line records.

    Returns ``(starts, finishes)`` where each id is the harness call id (or
    ``None`` when the line carries none). Claude: ``tool_use`` blocks in an
    assistant message and ``tool_result`` blocks (keyed by ``tool_use_id``) in
    a user message; sidechain entries are a subagent's and are skipped, as for
    the context reading. Codex: a ``response_item`` whose payload is a
    ``function_call`` / ``custom_tool_call`` and its ``*_output`` pair, keyed
    by ``call_id``. Pi: ``toolCall`` blocks in an assistant message and a
    ``toolResult`` message carrying ``toolCallId``.
    """
    if entry.get("isSidechain"):
        return [], []
    payload = entry.get("payload")
    if entry.get("type") == "response_item" and isinstance(payload, dict):
        kind = payload.get("type")
        cid = payload.get("call_id")
        if cid is None:
            cid = payload.get("id")
        cid_s = str(cid) if cid is not None else None
        if kind in ("function_call", "custom_tool_call"):
            return [cid_s], []
        if kind in ("function_call_output", "custom_tool_call_output"):
            return [], ([cid_s] if cid_s is not None else [])
        return [], []
    msg = entry.get("message")
    if not isinstance(msg, dict):
        return [], []
    role = msg.get("role")
    if role == "assistant":
        content = msg.get("content")
        if not isinstance(content, list):
            return [], []
        starts: List[Optional[str]] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") in ("tool_use", "toolCall"):
                bid = block.get("id")
                starts.append(str(bid) if bid is not None else None)
        return starts, []
    if role == "user":
        content = msg.get("content")
        if not isinstance(content, list):
            return [], []
        ends: List[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                bid = block.get("tool_use_id")
                if bid is not None:
                    ends.append(str(bid))
        return [], ends
    if role == "toolResult":
        cid = msg.get("toolCallId")
        if cid is not None:
            return [], [str(cid)]
        content = msg.get("content")
        ends = []
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") in ("tool_result", "toolResult"):
                    bid = block.get("tool_use_id") or block.get("toolCallId") or block.get("id")
                    if bid is not None:
                        ends.append(str(bid))
        return [], ends
    return [], []


def tool_calls_in(entry: dict) -> int:
    """How many tool calls one transcript line records, in any harness.

    Claude: ``tool_use`` blocks in an assistant message (sidechain entries
    are a subagent's and are skipped, as for the context reading). Codex: a
    ``response_item`` whose payload is a ``function_call`` or
    ``custom_tool_call``. Pi: ``toolCall`` blocks in an assistant message.
    """
    starts, _ = _tool_entry_events(entry)
    return len(starts)


def read_tool_times(path: Path, since: float) -> Optional[List[float]]:
    """Times of the tool calls in ``path`` made at or after ``since``.

    Reads from the end and widens, like :func:`read_tail`, until a line
    older than ``since`` shows the window is covered or ``MAX_TAIL`` is
    spent. ``None`` when the file cannot be read.
    """
    state = _tool_read_tail(path, since)
    return None if state is None else state.times


def tool_calls_for_session(sdef, now: Optional[float] = None) -> Optional[int]:
    """Tool calls this session made in the last :data:`TOOL_WINDOW` seconds.

    ``None`` when there is no transcript to read (unsupported harness, no
    conversation yet), so "not known" never renders as zero. Cached against
    the file's identity: the tail is read once per change of the file, and
    the count is taken against ``now`` at every ask. Everything older than
    the window before the file's own mtime is out of the window for every
    later ``now`` as well, so that is where the read may stop.
    """
    return count_tool_calls(tool_times_for_session(sdef), now)


def _tool_state_for_session(sdef) -> Optional[_ToolRead]:
    """The cached tool read for ``sdef``, or ``None`` when there is no
    transcript to read (the shared body of :func:`tool_times_for_session`
    and :func:`tool_pulse_calls_for_session`).

    A transcript that only grew is read from where the last read stopped, so
    a session that keeps writing costs the appended lines, not the tail again
    (claunch-0ephi.22). A file that shrank, was replaced, or changed without
    growing is read from the tail as before, and so is a file that appended
    more than ``MAX_TAIL`` bytes since the last read -- the append pays the same
    budget as the tail read instead of reading the whole gap under the cache
    lock (claunch-0ephi.22.2: an idle tab, then a busy session, was read whole).

    The file is read outside ``_tool_reads_lock``. Each cached state is
    absolute (the offset it read to, the calls it holds), so two readers that
    parse the same appended bytes publish the same answer; the lock only keeps
    a lookup from racing a publish, and a publish never moves a cached entry
    backwards.
    """
    if _dsh_harness_entry(sdef) is not None:
        # dsh logs are compressed and their events carry ``time`` rather than
        # the JSONL lines this counter parses; an unknown count is not zero.
        return None
    path = transcript_of(sdef)
    if path is None:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    key = str(path)
    ident = (st.st_dev, st.st_ino)
    sig = (st.st_mtime_ns, st.st_size)
    since = st.st_mtime - TOOL_WINDOW
    with _tool_reads_lock:
        cached = _tool_reads.get(key)
    if cached is not None and cached.ident == ident and cached.sig == sig:
        return cached
    state = None
    if (cached is not None and cached.ident == ident
            and st.st_size > cached.offset
            and st.st_size - cached.offset <= MAX_TAIL):
        state = _tool_read_appended(path, cached, st, since)
    if state is None:
        state = _tool_read_tail(path, since)
    if state is None:
        return None
    with _tool_reads_lock:
        current = _tool_reads.get(key)
        if current is None or (current.ident == state.ident
                               and current.offset <= state.offset):
            _tool_reads[key] = state  # never move a cached entry backwards
    return state


def tool_times_for_session(sdef) -> Optional[List[float]]:
    """The tool-call times :func:`tool_calls_for_session` counts, or ``None``
    when there is no transcript to read. The list is the cache's own: read it,
    do not change it (newest first, the last :data:`TOOL_WINDOW` seconds)."""
    state = _tool_state_for_session(sdef)
    return None if state is None else state.times


def tool_pulse_state_for_session(sdef) -> Optional[Tuple[List[float], List[dict]]]:
    """``(times, calls)`` from one cached read of the session's transcript, or
    ``None`` when there is no transcript to read. The two lists come from the
    same snapshot so a reader that needs both (the tool-pulse route) looks the
    transcript up once and reports one moment. The lists are the cache's own:
    read them, do not change them."""
    state = _tool_state_for_session(sdef)
    if state is None:
        return None
    return state.times, state.calls


def tool_pulse_calls_for_session(sdef) -> Optional[List[dict]]:
    """The tool calls behind :func:`tool_times_for_session`, with their run
    time when the transcript pairs them: chronological dicts
    ``{"at": epoch seconds, "ms": milliseconds or None while unfinished,
    "id": harness call id}``. ``None`` when there is no transcript to read.
    The list is the cache's own: read it, do not change it.

    A call's duration is the distance between the line that records its start
    (``tool_use`` / Codex ``function_call`` / Pi ``toolCall``) and the line
    that records its result, paired by the harness call id.
    """
    state = _tool_state_for_session(sdef)
    return None if state is None else state.calls


def _tool_events_in(blob: bytes, since: float, *, skip_first: bool
                    ) -> Tuple[List[Tuple[float, str, Optional[str]]], bool]:
    """Tool call start and finish events in ``blob`` at or after ``since``,
    oldest line first: ``(at, kind, call_id)`` with kind ``"start"`` or
    ``"finish"``.

    ``skip_first`` drops the leading line: the read began mid-line. The second
    value says a line older than ``since`` was seen, so the window is covered
    and the caller need not widen. A trailing line that is not JSON yet (the
    harness in the middle of a write) is skipped like any unreadable line.
    """
    parts = blob.split(b"\n")
    if skip_first and parts:
        parts = parts[1:]
    events: List[Tuple[float, str, Optional[str]]] = []
    covered = False
    for raw in parts:
        raw = raw.strip()
        if not raw:
            continue
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        at = _entry_time(entry)
        if at is None:
            continue
        if at < since:
            covered = True
            continue
        starts, finishes = _tool_entry_events(entry)
        for cid in starts:
            events.append((at, "start", cid))
        for cid in finishes:
            events.append((at, "finish", cid))
    return events, covered


def _apply_tool_events(
    events: List[Tuple[float, str, Optional[str]]],
    since: float,
    old_calls: Optional[List[dict]] = None,
    old_pending: Optional[Dict[str, dict]] = None,
) -> Tuple[List[dict], Dict[str, dict]]:
    """Pair start and finish events into chronological calls.

    An unfinished call keeps ``"ms": None`` so a running tool is reported as
    such; a finish whose id was never started is ignored. Kept calls from an
    earlier read are copied (the cached state is shared by readers) and
    dropped once their start falls before ``since``; a finish appended later
    still finds the unfinished copy through ``pending``.
    """
    calls: List[dict] = []
    pending_ids = set(old_pending) if old_pending else set()
    pending: Dict[str, dict] = {}
    if old_calls:
        for call in old_calls:
            if call.get("at", 0) < since:
                continue
            copy = {"at": call["at"], "ms": call.get("ms"),
                    "id": call.get("id")}
            calls.append(copy)
            cid = copy.get("id")
            if cid is not None and copy["ms"] is None and cid in pending_ids:
                pending[cid] = copy
    for at, kind, cid in events:
        if kind == "start":
            call = {"at": at, "ms": None, "id": cid}
            calls.append(call)
            if cid is not None:
                pending[cid] = call
        elif cid is not None:
            call = pending.pop(cid, None)
            if call is not None:
                call["ms"] = max(0, int(round((at - call["at"]) * 1000.0)))
    return calls, pending


def _consumed(blob: bytes, start: int) -> int:
    """The byte just past the last whole line of ``blob`` (which began at
    ``start``). A final line with no newline is only consumed when it already
    parses as JSON; otherwise it is left for the read after the write ends,
    so half a line is never counted as a whole one."""
    if not blob:
        return start
    cut = blob.rfind(b"\n")
    if cut + 1 == len(blob):
        return start + cut + 1
    tail = blob[cut + 1:].strip()
    if tail:
        try:
            if isinstance(json.loads(tail), dict):
                return start + len(blob)
        except ValueError:
            pass
    return start + cut + 1 if cut >= 0 else start


def _tool_read_tail(path: Path, since: float) -> Optional[_ToolRead]:
    """Read the tail of ``path`` back to ``since`` (widening to ``MAX_TAIL``),
    and remember where the read stopped so an append can resume there."""
    try:
        st = path.stat()
    except OSError:
        return None
    size = st.st_size
    window = FIRST_CHUNK
    while True:
        start = max(0, size - window)
        try:
            with path.open("rb") as fh:
                fh.seek(start)
                blob = fh.read(size - start)
        except OSError:
            return None
        events, covered = _tool_events_in(blob, since, skip_first=start > 0)
        if covered or window >= size or window >= MAX_TAIL:
            calls, pending = _apply_tool_events(events, since)
            return _ToolRead((st.st_dev, st.st_ino), (st.st_mtime_ns, size),
                             _consumed(blob, start), calls, pending)
        window = min(window * 4, MAX_TAIL)


def _tool_read_appended(path: Path, state: _ToolRead, st: os.stat_result,
                        since: float) -> Optional[_ToolRead]:
    """Parse only the bytes appended since ``state`` read the file.

    The caller passes this only when the appended span fits ``MAX_TAIL``: a
    longer gap is read by :func:`_tool_read_tail`, so neither path spends more
    than ``MAX_TAIL`` on one transcript (claunch-0ephi.22.2).
    """
    start = state.offset
    size = st.st_size
    if start < 0 or start > size:
        return None
    try:
        with path.open("rb") as fh:
            fh.seek(start)
            blob = fh.read(size - start)
    except OSError:
        return None
    events, _ = _tool_events_in(blob, since, skip_first=False)
    calls, pending = _apply_tool_events(events, since, state.calls, state.pending)
    return _ToolRead(state.ident, (st.st_mtime_ns, size),
                     _consumed(blob, start), calls, pending)


def count_tool_calls(times: Optional[List[float]],
                     now: Optional[float] = None) -> Optional[int]:
    """How many of ``times`` fall within :data:`TOOL_WINDOW` of ``now``."""
    if times is None:
        return None
    at = time.time() if now is None else now
    return sum(1 for t in times if at - t <= TOOL_WINDOW)


#: Default seconds of tool-call times :func:`tool_pulse` returns. The terminal's
#: pulse line (#term-fx-line, claunch-01zv7) polls it a few times a second and
#: only draws the last half minute.
TOOL_PULSE_WINDOW = 30.0


def tool_pulse(times: Optional[List[float]], now: Optional[float] = None,
               window: float = TOOL_PULSE_WINDOW) -> List[float]:
    """The tool-call times within ``window`` seconds of ``now``, oldest first.

    ``times`` is what :func:`tool_times_for_session` keeps (newest first, the
    last :data:`TOOL_WINDOW` seconds). ``[]`` when there is no reading at all;
    the caller reports whether ``times`` was ``None`` (unknown) separately, so
    "no transcript" never reads as "no calls".
    """
    if not times:
        return []
    at = time.time() if now is None else now
    floor = at - max(0.0, float(window))
    return sorted(t for t in times if floor <= t <= at)


def tool_pulse_calls(calls: Optional[List[dict]],
                     now: Optional[float] = None,
                     window: float = TOOL_PULSE_WINDOW) -> List[dict]:
    """The tool calls within ``window`` seconds of ``now``, oldest first.

    ``calls`` is what :func:`tool_pulse_calls_for_session` keeps; each entry
    of the answer is ``{"at": epoch seconds, "ms": milliseconds or None}``
    (``None`` while the call has not returned). ``[]`` when there is no
    reading at all; the caller reports whether ``calls`` was ``None``
    (unknown) separately. A call stamped ahead of ``now`` is not yet in the
    window.
    """
    if not calls:
        return []
    at = time.time() if now is None else now
    floor = at - max(0.0, float(window))
    out: List[dict] = []
    for call in calls:
        if not isinstance(call, dict):
            continue
        try:
            t = float(call["at"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (floor <= t <= at):
            continue
        ms = call.get("ms")
        try:
            ms_out = None if ms is None else max(0, int(ms))
        except (TypeError, ValueError):
            ms_out = None
        out.append({"at": t, "ms": ms_out})
    out.sort(key=lambda c: c["at"])
    return out


def _utf16_units(text: str) -> List[int]:
    data = str(text).encode("utf-16-le", "surrogatepass")
    return [int.from_bytes(data[i:i + 2], "little") for i in range(0, len(data), 2)]


def _dsh_safe(unit: int) -> bool:
    ch = chr(unit)
    return (
        ("A" <= ch <= "Z") or ("a" <= ch <= "z") or ("0" <= ch <= "9")
        or ch in "._-"
    )


def dsh_project_key(cwd: str) -> str:
    """The session directory key dsh derives from a project path."""
    if not cwd:
        raise ValueError("cannot encode an empty project path")
    out: List[str] = []
    separator_run = False
    for unit in _utf16_units(cwd):
        ch = chr(unit)
        if ch in "/\\:":
            if not separator_run:
                out.append("-")
            separator_run = True
        elif ch != "~" and _dsh_safe(unit):
            out.append(ch)
            separator_run = False
        else:
            out.append("~" + format(unit, "04X"))
            separator_run = False
    slug = "".join(out).lstrip("-") or "root"
    return f"--{slug[:251]}--"


def dsh_encode_segment(raw: str) -> str:
    """Encode one dsh path segment (``encodeSegment`` in its persistence code)."""
    if not raw:
        raise ValueError("cannot encode an empty path segment")
    if raw == ".":
        return "~002E"
    if raw == "..":
        return "~002E~002E"
    out: List[str] = []
    for unit in _utf16_units(raw):
        if chr(unit) != "~" and _dsh_safe(unit):
            out.append(chr(unit))
        else:
            out.append("~" + format(unit, "04X"))
    return "".join(out)


def dsh_session_file(home, cwd: str, conversation_id: str) -> Path:
    """Path of one dsh session log under its profile home (``DSH_HOME``)."""
    return (
        Path(home)
        / "sessions"
        / dsh_project_key(cwd)
        / dsh_encode_segment(str(conversation_id))
        / "session.v4.jsonl.zstd"
    )


def _dsh_harness_entry(sdef):
    """The harness declaration when ``sdef`` uses the dsh adapter, else None."""
    harness = str(getattr(sdef, "harness", None) or CLAUDE_HARNESS)
    if harness in (CLAUDE_HARNESS, CODEX_HARNESS, PI_HARNESS):
        return None
    try:
        entry = harness_registry.get(harness)
    except Exception:  # noqa: BLE001 - an unreadable registry is "not dsh"
        return None
    if entry is not None and getattr(entry, "provider_adapter", "") == dsh_provider.ADAPTER:
        return entry
    return None


def transcript_of(sdef) -> Optional[Path]:
    """This session's supported transcript, with path lookup caching."""
    harness = str(getattr(sdef, "harness", None) or CLAUDE_HARNESS)
    # The harnesses with a record this module can read. Anything else reads
    # as "not known", never as zero. (Membership is checked at call time so a
    # test may stand another name in for claude's.)
    dsh_entry = _dsh_harness_entry(sdef)
    if harness not in (CLAUDE_HARNESS, CODEX_HARNESS, PI_HARNESS) and dsh_entry is None:
        return None
    cid = getattr(sdef, "conversation_id", None)
    if not cid:
        return None
    profile = str(getattr(sdef, "profile", "") or "")
    key = (
        harness,
        profile,
        str(cid),
        str(getattr(sdef, "cwd", "") or ""),
    )
    hit = _located.get(key)
    now = time.monotonic()
    if hit is not None:
        path, when = hit
        if path is not None and path.is_file():
            return path
        if path is None and now - when < MISS_TTL:
            return None
    if harness == CLAUDE_HARNESS:
        # Every live session is asked for at each persist, on the event loop
        # (reconcile_models). The id search answers from one revalidation of
        # the profile's project dirs per MISS_TTL -- the staleness a miss
        # already has here -- instead of a listing per session
        # (claunch-lrt95.18: 2.79 s for one quick-fork's persist).
        path = locate_transcript(sdef, max_age=MISS_TTL)
    else:
        try:
            prof = profile_mod.require_selector(profile)
            entry = dsh_entry or harness_registry.get(harness)
            if entry is None:
                path = None
            elif harness == CODEX_HARNESS:
                # One reading of the rollouts for every row of a list that
                # asks within MISS_TTL -- the staleness a miss already has
                # here (claunch-cb65c). A rollout created after that reading
                # can stay unseen up to about 2 x MISS_TTL (index age plus
                # this miss cache); a session's rollout appears on its first
                # turn, so that delay only touches a brand-new session.
                path = codex_sessions.find(
                    entry.profile_home(prof.config_dir), str(cid), max_age=MISS_TTL
                )
            elif harness == PI_HARNESS:
                # Pi: the file claunch itself named at launch (``--session``)
                # under the per-profile home the runner hands pi as its
                # PI_CODING_AGENT_DIR. No scan -- the path is a function of
                # (home, cwd, id), so a missing file is simply no reading yet.
                candidate = Path(pi_session_file(
                    str(entry.profile_home(prof.config_dir)),
                    os.path.abspath(str(getattr(sdef, "cwd", "") or os.getcwd())),
                    str(cid),
                ))
                path = candidate if candidate.is_file() else None
            elif getattr(entry, "provider_adapter", "") == dsh_provider.ADAPTER:
                # dsh: one zstd JSONL generation under the DSH_HOME the runner
                # sets to this harness's profile home. The path is a function
                # of (home, cwd, session id), so a missing file is no reading
                # yet rather than a reason to scan.
                candidate = dsh_session_file(
                    entry.profile_home(prof.config_dir),
                    os.path.abspath(str(getattr(sdef, "cwd", "") or os.getcwd())),
                    str(cid),
                )
                path = candidate if candidate.is_file() else None
            else:
                path = None
        except Exception:
            # A deleted profile or unreadable harness registry must not make
            # the session-list endpoint fail.  The path cache retries misses.
            path = None
    _located[key] = (path, now)
    return path


def for_session(sdef) -> Optional[dict]:
    """One session's context reading, cached against the file's own identity."""
    path = transcript_of(sdef)
    if path is None:
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    key = str(path)
    cached = _reads.get(key)
    if cached is not None and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
        return cached[2]
    harness = getattr(sdef, "harness", None)
    if harness == CODEX_HARNESS:
        reading = read_codex_tail(path)
    elif harness == PI_HARNESS:
        reading = read_pi_tail(path)
    elif _dsh_harness_entry(sdef) is not None:
        reading = read_dsh_tail(path)
    else:
        reading = read_tail(path, usage_of, claude_effort_of,
                            claude_effort_stop)
    _reads[key] = (stat.st_mtime, stat.st_size, reading)
    return reading


def _window_value(raw) -> Optional[int]:
    """``raw`` as a usable window, or ``None`` — an unset, empty or garbled
    value means "no window is configured", never a window of zero."""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def compact_window_of(sdef) -> Optional[int]:
    """The threshold this session compacts at: :func:`_compact_window_of`,
    and for a codex or pi session that declares none, its compaction
    range's min (claunch-2cqjp) -- the value the spawn handed the
    translator. Not remembered per profile: the range is the session's."""
    value = _compact_window_of(sdef)
    if value is None:
        return fallback_compact_at(sdef)
    return value


def _compact_window_of(sdef) -> Optional[int]:
    """The ``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` this session's child sees.

    Resolved with the same precedence :func:`runner.child_env` and
    ``build_command`` apply at spawn — the session's own env over the profile
    chain over the provider's env over the daemon's environment — because the
    number is only worth drawing if it is the one claude is actually acting
    on. The profile/provider legs read the config store, so their answer is
    remembered for ``WINDOW_TTL``; a session whose own env pins the var skips
    all of that. Anything unresolvable (a deleted profile, an unknown
    provider) degrades to the daemon's environment: that is what the spawn's
    base env was, and a wrong extra leg must not turn into a wrong number.
    """
    own = getattr(sdef, "env", None) or {}
    if (getattr(sdef, "harness", None) == CLAUDE_HARNESS
            and auto_compact_off(own)):
        # Nothing compacts this session automatically, so there is no
        # threshold to draw; the gauge falls back to the model's window.
        return None
    claude = getattr(sdef, "harness", None) in (None, "", CLAUDE_HARNESS)
    if claude and compact_range_mod.RANGE_ENV in own:
        # The session's own range: its max is what the spawn wrote
        # (compact_range.apply), over any window (claunch-iod34).
        rng = compact_range_mod.of_env(own, context_window=declared_context_window(sdef))
        if rng is not None:
            return rng[1]
    if COMPACT_WINDOW_ENV in own and not (
            claude and compact_range_mod.RANGE_ENV in lineage_env_of(sdef)):
        return _window_value(own[COMPACT_WINDOW_ENV])
    key = (str(getattr(sdef, "profile", "") or ""),
           str(getattr(sdef, "borrow", "") or ""),
           bool(getattr(sdef, "null_token", False)))
    hit = _windows.get(key)
    now = time.monotonic()
    if hit is not None and now - hit[1] < WINDOW_TTL:
        return hit[0]
    raw = os.environ.get(COMPACT_WINDOW_ENV)
    declared = None
    try:
        prof = profile_mod.require_selector(
            str(getattr(sdef, "profile", "") or "")
        )
        if not getattr(sdef, "null_token", False):
            borrow = getattr(sdef, "borrow", None)
            auth = profile_mod.require(str(borrow)) if borrow else prof
            # The spec's auto_compact_at is what every harness is launched
            # with (Claude's env var, Codex's -c limit, Pi's reserve).
            declared = providers.spec_for(
                prof, providers.resolve_name(auth)
            ).auto_compact_at
        chain = lineage.effective_env(prof)
        raw = chain.get(COMPACT_WINDOW_ENV, raw)
        if getattr(sdef, "harness", None) in (None, "", CLAUDE_HARNESS):
            rng = compact_range_mod.of_env({**chain, **own}, context_window=declared_context_window(sdef))
            if rng is not None:
                _windows[key] = (rng[1], now)
                return rng[1]
    except Exception:
        pass
    if getattr(sdef, "harness", None) != CLAUDE_HARNESS:
        # Claude's raw variable (shell, profile env) is Claude's knob alone;
        # another harness compacts at what the spec declared and its
        # translator handed it (Codex's -c limit, Pi's reserve).
        value = declared
    else:
        value = _window_value(raw)
        if declared and COMPACT_WINDOW_ENV not in lineage_env_of(sdef):
            value = declared
    _windows[key] = (value, now)
    return value


#: The harnesses whose translator writes ``auto_compact_at`` as their own
#: compaction threshold -- the ones a range's min can reach (claunch-2cqjp).
RANGE_FALLBACK_HARNESSES = (CODEX_HARNESS, PI_HARNESS)


def fallback_compact_at(sdef) -> Optional[int]:
    """Where a codex or pi session compacts under a compaction range, or ``None``.

    Those harnesses have no idle ``/compact`` of their own, so a range there
    falls back to compacting at its ``min`` (claunch-2cqjp). The order is
    claunch-iod34's design: the session's own window, then the profile's
    ``auto_compact_at`` (``runner.harness_translation`` keeps it over this
    value), then ``min``. The translator writes it as the harness's own
    threshold (Codex's ``-c`` limit, Pi's reserve). The env is layered as
    :func:`compact_range_of` layers it, and auto compact switched off wins
    the same way. Claude sessions use the range itself and get ``None``, and
    so does every other harness: only the codex and pi translators write
    ``auto_compact_at`` (a dsh harness's adapter has no compaction knob)."""
    if getattr(sdef, "harness", None) not in RANGE_FALLBACK_HARNESSES:
        return None
    own = getattr(sdef, "env", None) or {}
    if _window_value(own.get(COMPACT_WINDOW_ENV)) is not None:
        return None
    merged = dict(lineage_env_of(sdef)) if compact_range_mod.RANGE_ENV not in own else {}
    merged.update(own)
    # The provider lookup behind the window cut runs only for a session that
    # has a range: every other codex or pi launch pays for the env read alone.
    if compact_range_mod.of_env(merged) is None:
        return None
    rng = compact_range_mod.of_env(merged, context_window=declared_context_window(sdef))
    return rng[0] if rng is not None else None


def compact_range_of(sdef) -> Optional[Tuple[int, int]]:
    """This claude session's compaction range ``(min, max)``, or ``None``.

    The session's own env over its profile chain's env, as the spawn layers
    them; auto compact switched off in the session's own env wins
    (claunch-iod34). Other harnesses have no range."""
    if getattr(sdef, "harness", None) not in (None, "", CLAUDE_HARNESS):
        return None
    own = getattr(sdef, "env", None) or {}
    merged = dict(lineage_env_of(sdef)) if compact_range_mod.RANGE_ENV not in own else {}
    merged.update(own)
    return compact_range_mod.of_env(merged, context_window=declared_context_window(sdef))


def lineage_env_of(sdef) -> dict:
    """The profile chain's raw env, ``{}`` when it cannot be read."""
    try:
        prof = profile_mod.require_selector(
            str(getattr(sdef, "profile", "") or "")
        )
        return lineage.effective_env(prof)
    except Exception:
        return {}


def declared_context_window(sdef) -> Optional[int]:
    """The spec's ``context_window`` for this session's backend, if any.

    Remembered for ``WINDOW_TTL`` per (profile, borrow), as
    :func:`compact_window_of` is: the resolution walks the profile chain and
    the provider registry through the config store, and the session list asked
    it again for every row on every poll -- the largest share of the GIL that
    list's worker held while the event loop waited (claunch-2t37a).
    """
    key = (str(getattr(sdef, "profile", "") or ""),
           str(getattr(sdef, "borrow", "") or ""))
    hit = _declared.get(key)
    now = time.monotonic()
    if hit is not None and now - hit[1] < WINDOW_TTL:
        return hit[0]
    try:
        prof = profile_mod.require_selector(key[0])
        borrow = getattr(sdef, "borrow", None)
        auth = profile_mod.require(str(borrow)) if borrow else prof
        value = providers.spec_for(prof, providers.resolve_name(auth)).context_window
    except Exception:
        value = None
    _declared[key] = (value, now)
    return value


class _BorrowView:
    """``sdef`` with its ``borrow`` replaced, so the per-(profile, borrow)
    resolvers above answer for one side of a borrowed session."""

    def __init__(self, sdef, borrow: str):
        self._sdef = sdef
        self.borrow = borrow

    def __getattr__(self, name):
        return getattr(self._sdef, name)


def series_limits(sdef, reading: Optional[dict] = None) -> dict:
    """What the overlay's token chart draws its height axis against.

    ``sides`` has one entry per account the session can be running on: its
    own profile, and for a borrowed session the lender as well (the
    transcript does not say which one answered a request, so both thresholds
    are drawn). Each side carries ``label``, ``window`` (its context window:
    what the harness records, else the spec's ``context_window``) and
    ``compact`` (its auto-compact threshold). Pi applies ``auto_compact_at``
    only as ``context_window - reserveTokens``, so a Pi side without a window
    has no threshold. ``top`` is the larger window; Claude records none, so
    without a declared one it is the gauge's 1M domain. ``None`` when nothing
    is known (the chart then tops at the largest request).
    """
    profile = str(getattr(sdef, "profile", "") or "")
    borrow = str(getattr(sdef, "borrow", "") or "")
    harness = getattr(sdef, "harness", None)
    if borrow and not getattr(sdef, "null_token", False):
        views = [(profile, _BorrowView(sdef, "")), (borrow, sdef)]
    else:
        views = [(profile, sdef)]
    recorded = (reading or {}).get("model_context_window")
    sides = []
    for label, view in views:
        window = recorded or declared_context_window(view)
        compact = compact_window_of(view)
        if harness == PI_HARNESS and not window:
            compact = None
        sides.append({"label": label, "window": window or None,
                      "compact": compact or None})
    windows = [x["window"] for x in sides if x["window"]]
    top = max(windows) if windows else (
        SERIES_DOMAIN if harness == CLAUDE_HARNESS else None)
    return {"sides": sides, "top": top}


def attach(session) -> dict:
    """``session.info()`` with a ``context`` key when there is one to give.

    The key is absent rather than null when unknown, so a reader that draws it
    cannot accidentally render "not known" as a number. When a reading exists
    Claude readings also carry ``compact_window`` when one is configured.
    Codex's ``model_context_window`` is already part of its normalized
    reading.  The cached reading is copied before the Claude-only annotation
    is added, so cache entries remain shared safely across polls.
    """
    info = session.info()
    sdef = getattr(session, "sdef", None)
    # Tool calls in the last TOOL_WINDOW seconds, for the rail's busy grade.
    # Absent (not zero) when there is no transcript to count from.
    calls = tool_calls_for_session(sdef)
    if calls is not None:
        info["tool_calls"] = calls
    context = context_of(sdef, for_session(sdef))
    if context:
        info["context"] = context
    return info


def context_of(sdef, reading: Optional[dict]) -> Optional[dict]:
    """The row's ``context``: a copy of the transcript ``reading`` with the
    windows the configuration declares for ``sdef`` hung on it. Those come
    from the config store (cached for ``WINDOW_TTL``), never the transcript,
    so a caller that keeps a reading re-annotates it here on every ask."""
    if not reading:
        return None
    context = dict(reading)
    window = compact_window_of(sdef)
    if window:
        context["compact_window"] = window
        # The compaction range's min (claunch-iod34): past it the keep-warm
        # clock types /compact before the cache expires. Its max is the
        # compact_window above.
        rng = compact_range_of(sdef)
        if rng is not None and rng[1] == window:
            context["compact_range"] = [rng[0], rng[1]]
    # A harness that reports its own window (Codex) wins; otherwise the
    # spec's declared context_window draws the ceiling.
    if not context.get("model_context_window"):
        declared = declared_context_window(sdef)
        if declared:
            context["model_context_window"] = declared
    return context
