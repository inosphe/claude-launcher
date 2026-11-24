"""Session-wide estimate of when a session's context was last compacted.

A harness compacts (or ``/clear`` empties) a session's context on its own
schedule, and the daemon is told about it in three different ways, none of
them complete:

1. **hook** -- the SessionStart hook every claude session carries
   (:data:`harness.REBRIEF_HOOK_SETTINGS`, matcher ``compact|clear``) runs
   ``claunch rebrief``, which posts the hook payload to
   ``/api/sessions/{name}/conversation`` with its ``source``. Claude only.
2. **pty** -- the compaction notice the harness paints into the terminal
   (:mod:`compacting`). Claude's pattern only, today.
3. **ctxsize** -- the context size the harness recorded in its transcript
   (:mod:`ctxsize`: Claude, Codex, Pi; subagent requests are already left
   out there). A drop of ``compaction.ctx_drop`` (30%) or more against the largest
   reading since the last verdict is read as a compaction. It is the one
   signal that needs a file read, so it is read only when a consumer needs
   an answer, and at most once per ``compaction.ctx_cooltime`` (300 s) per session.

``/clear`` is treated as a compaction: the agent has lost the same things.

Signals 1 and 2 are pushed as they happen (:meth:`Tracker.record`); signal 3
is pulled (:meth:`Tracker.observe`). Several signals for one compaction (the
notice paints at the start, the hook fires at the end, the size drop is seen
on the next read) fold into one verdict: a signal within ``MERGE_WINDOW`` of
the previous verdict corroborates it instead of opening a new one. Each
verdict keeps the signals that saw it, and the counters derived from them
answer how often signal 3 also saw what the hook saw. A verdict counts in
that rate only once signal 3 was actually compared against it -- a reading
taken after the verdict, with an earlier reading to compare to (the
verdict's ``compared`` flag). Hook verdicts no reading compared are counted
apart (``hook_not_compared``): "not read" and "read but missed" are
different facts and the rate is ``hook_seen_by_ctxsize / hook_compared``.

When signal 3 is read: only while a consumer rule is on (the session
reminder's ``backoff`` or ``reduce``, the daemon's ``flow_reply_reduce``
through :meth:`Tracker.consume`) or ``compaction.measure`` is set. Then
the session reminder reads it for a session whose reminder source is past
its base interval -- that reading is the baseline (the peak) -- and again,
under the cooltime, after a hook or pty verdict no reading has compared yet
(:meth:`Tracker.unconfirmed`). With all of them off it is never read.

Consumers -- the session reminder and the ``flow_*`` replies
(claunch-2ybw3.8, :meth:`Tracker.consume`) -- read the state through one small API: a session's
verdict ``seq`` only grows, and each consumer acknowledges the seq it last
answered in full (:meth:`Tracker.mark_full`). :meth:`Tracker.pending` says
whether a verdict arrived since; :meth:`Tracker.needs_full` adds the cases
where the answer is not known (nothing acknowledged yet -- a daemon restart
starts there -- or no signal able to see a compaction for this session).

The state lives in memory; verdicts are also appended to
``<daemon dir>/compaction.jsonl`` so the detection rate survives a restart
as a record.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Callable, Dict, Optional

log = logging.getLogger("claunch.daemon.compaction")

SIGNAL_HOOK = "hook"
SIGNAL_PTY = "pty"
SIGNAL_CTX = "ctxsize"
SIGNALS = (SIGNAL_HOOK, SIGNAL_PTY, SIGNAL_CTX)

#: Defaults of the ``compaction`` daemon config block (store.DAEMON_DEFAULTS).
DEFAULT_CTX_DROP = 0.3
DEFAULT_CTX_COOLTIME = 300.0

#: Two signals this close together describe one compaction. A compaction
#: runs for minutes (the notice paints at its start, the hook fires at its
#: end) and the size reading lags by up to one cooltime, while two real
#: compactions need the context to refill by hundreds of thousands of tokens.
MERGE_WINDOW = 900.0

#: Verdicts kept per session in memory (the jsonl keeps all of them).
KEEP_VERDICTS = 50

#: Harnesses whose sessions carry the SessionStart compaction hook.
HOOK_HARNESSES = frozenset({"claude"})


def policy(cfg: Optional[dict]) -> dict:
    """The effective detector policy from the daemon config.

    The keys live in one ``compaction`` block of the ``daemon`` settings
    (store.DAEMON_DEFAULTS). The store merges a file's block over the
    defaults whole, so a key missing from a file's block falls back here.
    """
    block = (cfg or {}).get("compaction")
    block = block if isinstance(block, dict) else {}

    def num(key, default, floor):
        try:
            value = float(block.get(key, default))
        except (TypeError, ValueError):
            value = default
        return max(floor, value)

    drop = num("ctx_drop", DEFAULT_CTX_DROP, 0.0)
    return {
        SIGNAL_HOOK: bool(block.get("hook", True)),
        SIGNAL_PTY: bool(block.get("pty", True)),
        SIGNAL_CTX: bool(block.get("ctxsize", True)),
        "ctx_drop": min(drop, 0.95) if drop > 0 else DEFAULT_CTX_DROP,
        "ctx_cooltime": num("ctx_cooltime", DEFAULT_CTX_COOLTIME, 0.0),
        # Read signal 3 for the detection-rate record even when no consumer
        # rule (reminder backoff/reduce) is on. Off by default: with it off
        # and no consumer on, signal 3 is never read and every hook verdict
        # is counted as ``hook_not_compared``.
        "measure": bool(block.get("measure", False)),
    }


def _events_path():
    from . import paths

    return paths.daemon_dir() / "compaction.jsonl"


def _default_reader(sdef) -> Optional[dict]:
    from . import ctxsize

    return ctxsize.for_session(sdef)


class Tracker:
    """Per-session compaction verdicts, signal by signal."""

    def __init__(self, *, log_path: Optional[Callable] = _events_path) -> None:
        self._lock = threading.Lock()
        self._sessions: Dict[str, dict] = {}
        self._log_path = log_path

    # -- state ---------------------------------------------------------
    def _get(self, name: str) -> dict:
        st = self._sessions.get(name)
        if st is None:
            st = self._sessions[name] = {
                "seq": 0,
                "last_at": None,
                "signal": None,
                "detail": "",
                "counts": {s: 0 for s in SIGNALS},
                "verdicts": [],
                "acks": {},
                "ctx": {
                    "read_at": None, "tokens": None, "peak": None, "min": None,
                    "available": None,
                },
            }
        return st

    def forget(self, name: str) -> None:
        with self._lock:
            self._sessions.pop(name, None)

    def reset(self) -> None:
        """Drop everything (tests)."""
        with self._lock:
            self._sessions.clear()

    def _append(self, row: dict) -> None:
        if self._log_path is None:
            return
        try:
            path = self._log_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001 - the record never sinks a verdict
            log.debug("compaction event not written", exc_info=True)

    def _verdict(self, name: str, st: dict, signal: str, at: float,
                 detail: str, *, since: Optional[float] = None) -> bool:
        """Fold ``signal`` into the latest verdict or open a new one.

        ``since`` widens the match backwards for a pulled signal: a size
        drop seen now happened somewhere after the previous read.
        """
        st["counts"][signal] = st["counts"].get(signal, 0) + 1
        last = st["verdicts"][-1] if st["verdicts"] else None
        floor = at - MERGE_WINDOW
        if since is not None:
            floor = min(floor, since - 60.0)
        if last is not None and last["at"] >= floor:
            new = signal not in last["signals"]
            if new:
                last["signals"].append(signal)
            self._append({"at": at, "session": name, "event": "corroborate",
                          "seq": last["seq"], "signal": signal, "detail": detail})
            return False
        st["seq"] += 1
        st["last_at"] = at
        st["signal"] = signal
        st["detail"] = detail
        st["verdicts"].append(
            {"seq": st["seq"], "at": at, "signals": [signal], "detail": detail}
        )
        del st["verdicts"][:-KEEP_VERDICTS]
        if signal == SIGNAL_CTX:
            st["verdicts"][-1]["compared"] = True
        self._append({"at": at, "session": name, "event": "verdict",
                      "seq": st["seq"], "signal": signal, "detail": detail})
        log.info("compaction of %r estimated from %s (%s)", name, signal, detail)
        return True

    # -- pushed signals (hook, pty) -------------------------------------
    def record(self, name: str, signal: str, *, detail: str = "",
               at: Optional[float] = None, cfg: Optional[dict] = None) -> bool:
        """A pushed signal saw a compaction now. Returns True for a new verdict.

        ``cfg`` is the daemon config when the caller has it at hand; without
        it the store is read (the hook and the pty path are rare events).
        """
        if signal not in (SIGNAL_HOOK, SIGNAL_PTY):
            raise ValueError(f"not a pushed signal: {signal!r}")
        if cfg is None:
            cfg = _config()
        if not policy(cfg)[signal]:
            return False
        stamp = time.time() if at is None else at
        with self._lock:
            return self._verdict(name, self._get(name), signal, stamp, detail)

    # -- pulled signal (ctxsize) ----------------------------------------
    def observe(self, name: str, sdef, *, cfg: Optional[dict] = None,
                at: Optional[float] = None, force: bool = False,
                reader: Optional[Callable] = None) -> bool:
        """Read the context size if the cooltime allows; True for a new verdict."""
        pol = policy(cfg)
        if not pol[SIGNAL_CTX]:
            return False
        stamp = time.time() if at is None else at
        with self._lock:
            ctx = self._get(name)["ctx"]
            last_read = ctx["read_at"]
            if (not force and last_read is not None
                    and stamp - last_read < pol["ctx_cooltime"]):
                return False
            # Claimed before the read so two callers do not both read.
            ctx["read_at"] = stamp
        try:
            reading = (reader or _default_reader)(sdef)
        except Exception:  # noqa: BLE001 - an unreadable transcript is no reading
            reading = None
        tokens = None
        if reading:
            try:
                tokens = int(reading.get("tokens") or 0) or None
            except (TypeError, ValueError):
                tokens = None
        with self._lock:
            st = self._get(name)
            ctx = st["ctx"]
            ctx["available"] = tokens is not None
            if tokens is None:
                return False
            ctx["tokens"] = tokens
            peak = ctx["peak"]
            last = st["verdicts"][-1] if st["verdicts"] else None
            if (peak and last is not None and last_read is not None
                    and last["at"] >= last_read - 60.0):
                # This reading is compared against a verdict newer than the
                # previous reading: whatever it finds, it was looked for.
                last["compared"] = True
            if peak and tokens <= (1.0 - pol["ctx_drop"]) * peak:
                detail = f"{peak} -> {tokens} tokens"
                ctx["peak"] = tokens
                ctx["min"] = tokens
                return self._verdict(name, st, SIGNAL_CTX, stamp, detail,
                                     since=last_read)
            ctx["peak"] = max(peak or 0, tokens)
            ctx["min"] = tokens if ctx["min"] is None else min(ctx["min"], tokens)
            return False

    # -- consumers -------------------------------------------------------
    def seq(self, name: str) -> int:
        with self._lock:
            st = self._sessions.get(name)
            return st["seq"] if st else 0

    def pending(self, name: str, consumer: str) -> bool:
        """A verdict arrived after ``consumer`` last acknowledged one."""
        with self._lock:
            st = self._sessions.get(name)
            if st is None:
                return False
            acked = st["acks"].get(consumer)
            return acked is not None and st["seq"] > acked

    def unconfirmed(self, name: str) -> bool:
        """The latest verdict came from a pushed signal after the last size read.

        Reading the size then measures whether signal 3 sees what the hook
        or the notice saw -- the detection-rate record. Only while signal 3
        has something to compare against (a previous reading).
        """
        with self._lock:
            st = self._sessions.get(name)
            if st is None or not st["verdicts"]:
                return False
            last = st["verdicts"][-1]
            read_at = st["ctx"]["read_at"]
            return (SIGNAL_CTX not in last["signals"] and read_at is not None
                    and st["ctx"]["peak"] is not None and last["at"] >= read_at)

    def acknowledged(self, name: str, consumer: str) -> bool:
        with self._lock:
            st = self._sessions.get(name)
            return st is not None and consumer in st["acks"]

    def mark_full(self, name: str, consumer: str) -> None:
        """``consumer`` answered ``name`` in full: everything so far is seen."""
        with self._lock:
            st = self._get(name)
            st["acks"][consumer] = st["seq"]

    def certain(self, name: str, sdef, cfg: Optional[dict] = None) -> bool:
        """Whether some enabled signal is able to see this session compact.

        Claude carries the hook. Any harness with a readable context size is
        covered by signal 3. A session with neither is uncertain, and a
        consumer answers it in full.
        """
        pol = policy(cfg)
        harness = getattr(sdef, "harness", None) or "claude"
        if pol[SIGNAL_HOOK] and harness in HOOK_HARNESSES:
            return True
        if pol[SIGNAL_CTX]:
            with self._lock:
                st = self._sessions.get(name)
                if st is not None and st["ctx"]["available"]:
                    return True
        return False

    def needs_full(self, name: str, consumer: str, sdef=None,
                   cfg: Optional[dict] = None) -> Optional[str]:
        """Why ``consumer`` must answer in full now, or ``None``.

        ``"first"`` -- nothing acknowledged yet; ``"compaction"`` -- a verdict
        since the last full answer; ``"uncertain"`` -- no signal can see it.
        """
        if not self.acknowledged(name, consumer):
            return "first"
        if self.pending(name, consumer):
            return "compaction"
        if sdef is not None and not self.certain(name, sdef, cfg):
            return "uncertain"
        return None

    def consume(self, name: str, consumer: str, sdef=None, *,
                cfg: Optional[dict] = None, mark: bool = False,
                at: Optional[float] = None,
                reader: Optional[Callable] = None) -> Optional[str]:
        """One consumer's question "must I answer in full now?", answered and
        acknowledged in one step (the ``flow_*`` replies, claunch-2ybw3.8).

        The context size is read first (bounded by the cooltime), so a
        consumer that is on reads signal 3 by itself -- with no reminder rule
        on, nothing else would read it, and a session without the hook would
        stay uncertain. Returns :meth:`needs_full`'s reason; when there is one,
        or ``mark`` says the caller answers in full anyway, the answer counts
        as a full one (:meth:`mark_full`).
        """
        if sdef is not None:
            try:
                self.observe(name, sdef, cfg=cfg, at=at, reader=reader)
            except Exception:  # noqa: BLE001 - an unread size is an uncertain one
                log.debug("context size of %r not read", name, exc_info=True)
        why = self.needs_full(name, consumer, sdef, cfg)
        if sdef is None and why is None:
            why = "uncertain"
        if why is not None or mark:
            self.mark_full(name, consumer)
        return why

    def state(self, name: str) -> dict:
        """A copy of one session's state, with the detection-rate counters."""
        with self._lock:
            st = self._sessions.get(name)
            if st is None:
                return {}
            return _view(st)

    def snapshot(self) -> Dict[str, dict]:
        with self._lock:
            return {name: _view(st) for name, st in self._sessions.items()}


def _view(st: dict) -> dict:
    verdicts = [dict(v, signals=list(v["signals"])) for v in st["verdicts"]]
    hooked = [v for v in verdicts if SIGNAL_HOOK in v["signals"]]
    compared = [v for v in hooked if v.get("compared")]
    return {
        "seq": st["seq"],
        "last_at": st["last_at"],
        "signal": st["signal"],
        "detail": st["detail"],
        "counts": dict(st["counts"]),
        "acks": dict(st["acks"]),
        "ctx": dict(st["ctx"]),
        "verdicts": verdicts,
        # Signal 3 against the hook, over the verdicts kept in memory.
        "detection": {
            "hook_verdicts": len(hooked),
            # Rate = hook_seen_by_ctxsize / hook_compared.
            "hook_compared": len(compared),
            "hook_not_compared": len(hooked) - len(compared),
            "hook_seen_by_ctxsize": sum(1 for v in compared if SIGNAL_CTX in v["signals"]),
            "ctxsize_only": sum(1 for v in verdicts if v["signals"] == [SIGNAL_CTX]),
        },
    }


def _config() -> Optional[dict]:
    from .. import store

    try:
        return store.daemon_config()
    except Exception:  # noqa: BLE001 - an unreadable config keeps the defaults
        return None


#: The daemon's one tracker. Sessions are keyed by name.
TRACKER = Tracker()
