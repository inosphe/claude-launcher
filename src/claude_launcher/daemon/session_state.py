"""One summary of what a session is doing: ``state`` and ``on`` (claunch-hco3e).

Before this module a parent read a child's status off half a dozen places
(the rail's busy/idle dot, the cflow run, the window queue, the shell pane,
the child-stall clock) and still could not tell "waiting on a job" from
"stuck" (th-c3e992, 2026-12-15 16:10). The answer is computed here, once,
and every reader -- the ``children`` tool, the session list (rail), the
rail chip and the parent alert -- reads the same value.

``state`` is one of :data:`STATES`, judged in this order (the first that
holds wins):

``error``
    the process failed, or the harness shows an active fault.
``person``
    a person owes the next move: a pending shell suggestion, or a cflow
    choice whose chooser is the user.
``waiting``
    the session declared what it waits on (``on``) and that target still
    stands, or its run waits on a timer/window, or it queues for the window.
``job``
    it holds a window grant (a test run or a heavy run is in flight).
``working``
    it produced output within the stall threshold.
``holding-result``
    its cflow run finished and the session is still up: a result is owed
    to whoever started it.
``stalled``
    none of the above, and no progress signal for ``session_stall_after``
    seconds (default 900, user decision d-threshold). A warning only:
    nothing is stopped.

``on`` is ``{"kind", "id", "target"}``: what the session waits on, declared
with the ``on`` MCP tool or implied by a window request it made. ``target``
is ``live``, ``gone`` (the daemon looked and the target is not there any
more) or ``unknown`` (the look failed: a gds6 decision the resolver could
not read stays ``unknown``, claunch-hco3e.1).

Declarations are kept in one file under the daemon directory so a restart
keeps them (a session waiting on an issue hold is still waiting on it after
the daemon comes back).
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from . import paths

log = logging.getLogger(__name__)

ERROR = "error"
PERSON = "person"
WAITING = "waiting"
JOB = "job"
WORKING = "working"
HOLDING_RESULT = "holding-result"
STALLED = "stalled"
#: Every value ``state`` takes, in judging order.
STATES = (ERROR, PERSON, WAITING, JOB, WORKING, HOLDING_RESULT, STALLED)

#: The kinds an ``on`` declaration may name.
ON_KINDS = ("shell", "thread", "session", "issue", "gds6", "window")

LIVE = "live"
GONE = "gone"
UNKNOWN = "unknown"
TARGETS = (LIVE, GONE, UNKNOWN)

#: Seconds with no progress signal before a session reads ``stalled``
#: (user decision d-threshold: 15 minutes, warn only). Config key
#: ``session_stall_after`` in store.DAEMON_DEFAULTS.
DEFAULT_STALL_AFTER = 900.0

#: How long a resolved ``issue:`` target is reused before the board is asked
#: again: the board is a subprocess away, the other kinds are in memory.
ISSUE_TTL = 120.0


# --------------------------------------------------------------------------- #
# the judgement (pure)
# --------------------------------------------------------------------------- #
def judge(signals: Dict[str, Any]) -> Optional[str]:
    """The state for ``signals``, or None for a session that is not running.

    ``signals`` keys (all optional): ``exited``, ``failed``, ``fault``,
    ``held``, ``person``, ``on_target`` (the declared target's status),
    ``run_waiting``, ``window_queued``, ``window_holding``, ``quiet_for``
    (seconds since the last output), ``busy``, ``run_finished``,
    ``stall_after``.
    """
    if signals.get("failed") or (signals.get("fault") and not signals.get("exited")):
        return ERROR
    if signals.get("exited") and not signals.get("held"):
        return None
    if signals.get("person"):
        return PERSON
    if signals.get("on_target") == LIVE or signals.get("on_target") == UNKNOWN \
            or signals.get("run_waiting") or signals.get("window_queued"):
        return WAITING
    if signals.get("window_holding"):
        return JOB
    stall_after = float(signals.get("stall_after") or DEFAULT_STALL_AFTER)
    quiet = signals.get("quiet_for")
    if signals.get("busy") or (quiet is not None and float(quiet) < stall_after):
        if not signals.get("run_finished"):
            return WORKING
    if signals.get("run_finished"):
        return HOLDING_RESULT
    if signals.get("held"):
        # A held session's process is gone on purpose; its run waits on a
        # person's release, which is not a stall.
        return PERSON
    return STALLED


def parse_on(text: str) -> Dict[str, str]:
    """``"<kind>:<id>"`` as ``{"kind", "id"}``; ValueError when malformed."""
    text = str(text or "").strip()
    kind, sep, ident = text.partition(":")
    kind, ident = kind.strip().lower(), ident.strip()
    if not sep or not ident:
        raise ValueError('on must read "<kind>:<id>", e.g. "window:3f2a..."')
    if kind not in ON_KINDS:
        raise ValueError(f"on kind must be one of {', '.join(ON_KINDS)}")
    return {"kind": kind, "id": ident}


# --------------------------------------------------------------------------- #
# declarations (persisted)
# --------------------------------------------------------------------------- #
_lock = threading.Lock()


def _decl_path() -> Path:
    return paths.daemon_dir() / "session-on.json"


def _read_all() -> Dict[str, dict]:
    try:
        data = json.loads(_decl_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_all(data: Dict[str, dict]) -> None:
    path = _decl_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def declare(name: str, on: Optional[str], note: str = "") -> Optional[dict]:
    """Record what session ``name`` waits on; ``on`` empty clears it."""
    with _lock:
        data = _read_all()
        if not on:
            data.pop(name, None)
            _write_all(data)
            return None
        entry = dict(parse_on(on))
        entry["since"] = time.time()
        if note:
            entry["note"] = str(note)[:300]
        data[name] = entry
        _write_all(data)
        return dict(entry)


def declared(name: str) -> Optional[dict]:
    with _lock:
        entry = _read_all().get(name)
    return dict(entry) if isinstance(entry, dict) else None


def forget(name: str) -> None:
    """Drop ``name``'s declaration (its session ended)."""
    with _lock:
        data = _read_all()
        if data.pop(name, None) is not None:
            _write_all(data)


# --------------------------------------------------------------------------- #
# target resolution
# --------------------------------------------------------------------------- #
_issue_cache: Dict[str, tuple] = {}


def _issue_target(issue: str, cwd: str) -> str:
    """``gone`` when the board says the issue is closed or has no such id."""
    hit = _issue_cache.get(issue)
    now = time.monotonic()
    if hit and now - hit[0] < ISSUE_TTL:
        return hit[1]
    verdict = UNKNOWN
    try:
        proc = subprocess.run(
            ["claunch", "beads", "show", issue, "--json"],
            cwd=cwd or None, capture_output=True, text=True, timeout=30,
            encoding="utf-8", errors="replace",
        )
        if proc.returncode == 0 and proc.stdout.strip():
            doc = json.loads(proc.stdout)
            row = doc[0] if isinstance(doc, list) and doc else doc
            status = str((row or {}).get("status") or "")
            verdict = GONE if status == "closed" else LIVE
        elif "not found" in (proc.stderr or "").lower():
            verdict = GONE
    except (OSError, ValueError, subprocess.SubprocessError):
        verdict = UNKNOWN
    _issue_cache[issue] = (now, verdict)
    return verdict


def resolve(app, on: Dict[str, str], *, cwd: str = "") -> str:
    """``live``/``gone``/``unknown`` for a declared target."""
    kind, ident = on.get("kind"), str(on.get("id") or "")
    try:
        if kind == "window":
            window = app.get("window") if hasattr(app, "get") else None
            if window is None:
                return UNKNOWN
            entries = list(getattr(window, "_holders", [])) + list(getattr(window, "_queue", []))
            for entry in entries:
                if ident in (entry.get("grant_id"), entry.get("request_id")):
                    return LIVE
            return GONE
        if kind == "shell":
            shells = app.get("session_shells") if hasattr(app, "get") else None
            if shells is None:
                return UNKNOWN
            for shell in list(getattr(shells, "_shells", {}).values()):
                for row in shell.suggestions("pending"):
                    if row.get("id") == ident:
                        return LIVE
            return GONE
        if kind == "session":
            manager = app["manager"]
            try:
                return GONE if manager.get(ident).exited else LIVE
            except Exception:
                return GONE
        if kind == "issue":
            return _issue_target(ident, cwd)
        if kind == "thread":
            return _thread_target(app, ident)
        if kind == "gds6":
            return _gds6_target(app, ident)
    except Exception:
        log.debug("session_state: resolving %s failed", on, exc_info=True)
        return UNKNOWN
    return UNKNOWN


def _thread_target(app, tid: str) -> str:
    """``gone`` when the thread store has no such thread or it is closed."""
    threads = app.get("threads") if hasattr(app, "get") else None
    if threads is None:
        return UNKNOWN
    from ..threads.store import NotFound
    try:
        row = threads.get(tid)
    except NotFound:
        return GONE
    return GONE if str((row or {}).get("status") or "") == "closed" else LIVE


#: Seconds one gds6 look may take; past it the target stays ``unknown``.
GDS6_BUDGET = 5.0
_gds6_cache: Dict[str, tuple] = {}


def _gds6_target(app, ident: str) -> str:
    """A gds6 decision through the thread-card resolver (claunch-gi2ru).

    ``live`` while the decision is open or proposing, ``gone`` once it is
    answered or closed. A card gds6 did not serve (unreachable, refused,
    timed out) leaves the target ``unknown``: the resolver does not tell a
    deleted decision from a failed read, and a wrong ``gone`` would tell
    the parent its child is stalled."""
    hit = _gds6_cache.get(ident)
    now = time.monotonic()
    if hit and now - hit[0] < ISSUE_TTL:
        return hit[1]
    from .. import thread_cards, thread_cards_gds6
    token = ident if ident.startswith("gds6:") else f"gds6:{ident}"
    try:
        ref = thread_cards_gds6.parse_token(token)
    except thread_cards.EmbedError:
        return UNKNOWN
    if ref is None:
        return UNKNOWN
    ctx = thread_cards.ReadContext(app, app.get("threads") if hasattr(app, "get") else None, "")
    cards = thread_cards_gds6.resolve(ctx, [ref], budget=GDS6_BUDGET)
    card = cards[0] if cards else {}
    verdict = UNKNOWN
    if card.get("status") == "ok":
        # The card keeps the decision's state at its top level; its "gds6"
        # key holds only the reference (thread_cards_gds6.card_of).
        state = str(card.get("state") or "")
        verdict = GONE if state in ("answered", "closed") else LIVE
    _gds6_cache[ident] = (now, verdict)
    return verdict


# --------------------------------------------------------------------------- #
# signals and the summary
# --------------------------------------------------------------------------- #
def _stall_after() -> float:
    try:
        from .. import store

        return float(store.daemon_config().get("session_stall_after", DEFAULT_STALL_AFTER))
    except Exception:
        return DEFAULT_STALL_AFTER


def _run_signals(name: str, cwd: str) -> Dict[str, Any]:
    """What the session's cflow v2 run says: a person's choice or ask, a wait, done."""
    if not cwd:
        return {}
    try:
        from ..cflow2 import ir, runtime

        payload = runtime.status(cwd=cwd, scope=name, tick=False)
    except Exception:
        return {}
    status = payload.get("status")
    if not status or status == "idle":
        return {}
    out: Dict[str, Any] = {"run_status": status}
    if status in runtime.FINISHED_STATUSES:
        out["run_finished"] = True
        return out
    for choice in payload.get("choices") or []:
        if ir.CHOOSER_USER in set(choice.get("choosers") or [choice.get("chooser")]):
            out["person"] = "choice:" + str(choice.get("instance") or choice.get("node"))
            break
    if "person" not in out:
        # An ask every responder group ran out on falls to a person
        # (resolution "human"): the run waits on them, not on the session.
        # An ask still routed to agents, or one the driver approves itself
        # ("self"), is not a person's (claunch-szhd4). An ask a person
        # handed to the driver's parent is back in routing ("to-parent"),
        # so it reads as the parent's, not the person's.
        for ask in payload.get("asks") or []:
            if ask.get("resolution") == runtime.RES_HUMAN:
                out["person"] = "ask:" + str(ask.get("instance") or ask.get("node"))
                break
    if "person" not in out and status == runtime.ST_WAITING:
        # waiting_approval means a hold only a person releases is open
        # (``runtime._sync_waiting``): a loop or visit limit, a halt, or the
        # human ask above. Name the first hold the status lists; the run's
        # ``reason`` stands in when it lists none.
        held = [("loop", x) for x in payload.get("loop_limits") or []] \
            + [("visit", x) for x in payload.get("visit_limits") or []] \
            + [("halt", x) for x in payload.get("halted") or []]
        if held:
            kind, x = held[0]
            what = x.get("instance") or x.get("node") or x.get("monitor") \
                if isinstance(x, dict) else x
            out["person"] = f"hold:{kind} {what}"
        else:
            out["person"] = "hold:" + str(payload.get("reason") or status)
    if "person" not in out:
        # A wait on the plan-waiting gate (plan-wait, closure-gate-precheck-
        # wait): only the user's decision in the plan panel releases it --
        # the same test the rail uses (``ir.is_plan_wait``).
        for wait in payload.get("waits") or []:
            if wait.get("kind") == "wait" and ir.is_plan_wait(wait):
                out["person"] = "plan:" + str(wait.get("instance") or wait.get("node"))
                break
    if payload.get("waits") or payload.get("waiting_window"):
        out["run_waiting"] = True
    try:
        from .cflow2_clock import _stall_identity

        if _stall_identity(payload):
            # A task, choice or delegation waits on this session: cflow2's
            # child-stalled notice covers that wait (it names the node).
            out["run_on_driver"] = True
    except Exception:
        log.debug("session_state: reading %s's run tasks failed", name, exc_info=True)
    return out


def _epoch(value) -> Optional[float]:
    """An ISO-8601 stamp (or a number) as epoch seconds; None if unreadable."""
    if isinstance(value, (int, float)):
        return float(value) if value > 0 else None
    if not value:
        return None
    from datetime import datetime, timezone

    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def summarize(app, name: str, *, run: Optional[Callable[[str, str], dict]] = None,
              now: Optional[float] = None) -> Optional[dict]:
    """``{"state", "on", "why"}`` for session ``name``, or None when it is not
    running. ``run`` replaces the cflow reader (tests)."""
    manager = app["manager"]
    try:
        sess = manager.get(name)
    except Exception:
        return None
    now = time.time() if now is None else now
    cwd = getattr(getattr(sess, "sdef", None), "cwd", "") or ""
    signals: Dict[str, Any] = {
        "exited": bool(getattr(sess, "exited", False)),
        "failed": bool(getattr(sess, "failed_at", None)),
        "held": bool(getattr(sess, "exited", False) and getattr(sess, "held_at", None)),
        "stall_after": _stall_after(),
    }
    why = []
    try:
        fault = sess.fault() if callable(getattr(sess, "fault", None)) else None
        if fault and fault.get("active"):
            signals["fault"] = True
            why.append("harness fault")
    except Exception:
        pass
    if signals["exited"] and not signals["held"] and not signals["failed"]:
        return None
    if not signals["exited"]:
        try:
            status = sess.status()
            signals["busy"] = status == "busy"
        except Exception:
            status = None
        # The quiet time is the one the idle hold measures: no meaningful
        # screen change, keystroke or visit. ``last_output_at`` moves on every
        # byte, and the TUI repaints a spinner and an elapsed-time counter
        # while it waits, so a session judged on it never reads stalled.
        last = _epoch(getattr(sess, "last_output_at", None))
        if callable(getattr(sess, "quiet_for", None)):
            try:
                signals["quiet_for"] = float(sess.quiet_for())
            except Exception:
                log.debug("session_state: quiet_for(%s) failed", name, exc_info=True)
        elif last is not None:
            signals["quiet_for"] = max(0.0, now - last)
        elif callable(getattr(sess, "idle_since", None)):
            idle = sess.idle_since()
            signals["quiet_for"] = 0.0 if idle is None else float(idle)
    on = None
    shells = app.get("session_shells") if hasattr(app, "get") else None
    if shells is not None:
        try:
            shell = shells.get(name)
            pending = shell.suggestions("pending") if shell is not None else []
            mine = [r for r in pending if r.get("session") in (None, name)]
            if mine:
                signals["person"] = True
                on = {"kind": "shell", "id": mine[0].get("id")}
                why.append("shell suggestion pending")
        except Exception:
            pass
    run_sig = (run or _run_signals)(name, cwd) or {}
    if run_sig.get("person"):
        signals["person"] = True
        why.append("a person's answer: " + str(run_sig["person"]))
    signals["run_waiting"] = bool(run_sig.get("run_waiting"))
    signals["run_finished"] = bool(run_sig.get("run_finished"))
    run_on_driver = bool(run_sig.get("run_on_driver"))
    window = app.get("window") if hasattr(app, "get") else None
    if window is not None:
        held = [h for h in list(getattr(window, "_holders", [])) if h.get("session") == name]
        queued = [q for q in list(getattr(window, "_queue", [])) if q.get("session") == name]
        if held:
            signals["window_holding"] = True
            why.append(f"holds a {held[0].get('cls')} grant")
        if queued:
            signals["window_queued"] = True
            why.append(f"queued for a {queued[0].get('cls')} grant")
        if on is None and (queued or held):
            first = (queued or held)[0]
            on = {"kind": "window", "id": first.get("grant_id")}
    decl = declared(name)
    if decl:
        on = {"kind": decl["kind"], "id": decl["id"]}
        if decl.get("note"):
            on["note"] = decl["note"]
        on["declared"] = True
    if on is not None:
        on["target"] = resolve(app, on, cwd=cwd)
        if on.get("declared"):
            signals["on_target"] = on["target"]
    state = judge(signals)
    if state is None:
        return None
    if state == STALLED and signals.get("quiet_for") is not None:
        why.append(f"no output for {int(signals['quiet_for'])} s")
    row = {"state": state, "on": on, "why": "; ".join(why)}
    if run_on_driver:
        row["run_on_driver"] = True
    return row


class Cache:
    """The latest summary per session, filled off the event loop.

    The rail answers a two-second poll on the event loop and must not read
    run files or ask the board per row; it reads what the clock last
    computed here. The ``children`` tool reads the same entries (computing
    one that is missing), so both answer with the same value.
    """

    def __init__(self) -> None:
        self._rows: Dict[str, dict] = {}
        self._lock = threading.Lock()

    def get(self, name: str) -> Optional[dict]:
        with self._lock:
            row = self._rows.get(name)
        return dict(row) if row else None

    def put(self, name: str, row: Optional[dict]) -> Optional[dict]:
        with self._lock:
            old = self._rows.get(name)
            if row is None:
                self._rows.pop(name, None)
            else:
                self._rows[name] = dict(row, at=time.time())
        return old

    def names(self):
        with self._lock:
            return list(self._rows)


def cache_of(app) -> Cache:
    cache = app.get("session_state") if hasattr(app, "get") else None
    if not isinstance(cache, Cache):
        cache = Cache()
        try:
            app["session_state"] = cache
        except Exception:
            pass
    return cache


def current(app, name: str) -> Optional[dict]:
    """The summary every reader shows: the cached one, computed if absent."""
    cache = cache_of(app)
    row = cache.get(name)
    if row is None:
        row = summarize(app, name)
        cache.put(name, row)
    if row is not None:
        row.pop("at", None)
    return row


# --------------------------------------------------------------------------- #
# the clock: refresh the cache, tell the parent of a turn for the worse
# --------------------------------------------------------------------------- #
#: Seconds between passes.
CLOCK_POLL = 30.0
#: States a parent is told about when a child turns to them.
ALERT_STATES = (STALLED, ERROR)

#: The cache the most recently built clock fills; cflow2_clock reads it to
#: hold back its own child-stalled notice for a child that waits or runs a
#: job (it has no app to look the cache up on).
latest: Optional[Cache] = None


def _store_path() -> Path:
    return paths.daemon_dir() / "session-state.json"


def _load_store() -> Dict[str, dict]:
    try:
        data = json.loads(_store_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_store(rows: Dict[str, dict]) -> None:
    path = _store_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        log.debug("session_state: saving %s failed", path, exc_info=True)


def latest_state(name: str) -> Optional[str]:
    cache = latest
    row = cache.get(name) if cache is not None else None
    return row.get("state") if row else None


def transition(old: Optional[dict], new: Optional[dict]) -> Optional[str]:
    """What a parent is told about this change, or None.

    ``stalled``/``error`` when the child turned to one of them; ``gone``
    when the target it waits on was there before and is not now -- or, on
    first sight (a daemon restart), when a declared target is already gone.
    A child that waits or runs a job is never reported stalled: those
    states are judged before stalled, so it cannot read stalled at all.
    Nor is one whose cflow v2 run has a task waiting on it
    (``run_on_driver``): cflow2_clock's child-stalled notice is the one
    told about that wait, and two notices for one quiet child is noise.
    """
    if new is None:
        return None
    state = new.get("state")
    old_state = (old or {}).get("state")
    if state in ALERT_STATES and state != old_state:
        if not (state == STALLED and new.get("run_on_driver")):
            return state
    on = new.get("on") or {}
    if on.get("target") == GONE:
        prev = (old or {}).get("on") or {}
        same = prev.get("kind") == on.get("kind") and prev.get("id") == on.get("id")
        if not same or prev.get("target") != GONE:
            return GONE
    if old and (old.get("on") or {}).get("kind") == "window" and not new.get("on") \
            and old.get("restarted_from"):
        return GONE
    return None


def alert_block(child: str, kind: str, row: dict, *, old: Optional[dict] = None) -> str:
    """The child-stalled notice for a state turn (same header and event as
    cflow2_clock.child_stalled_block, so a scheduler reads one format)."""
    on = row.get("on") or (old or {}).get("on") or {}
    target = f"{on.get('kind')}:{on.get('id')} ({on.get('target', GONE)})" if on else "-"
    return "\n".join([
        "---",
        "# claunch: child-stalled -- machine-generated, not typed by the user",
        "event: child-stalled",
        f"session: {child}",
        f"state: {row.get('state')} (was {(old or {}).get('state') or 'unknown'})",
        f"reason: {kind}",
        f"on: {target}",
        f"why: {row.get('why') or '-'}",
        "protocol: your child session turned to a state that needs a look "
        "(stalled: no progress signal; error: it failed; gone: what it waited "
        "on is not there any more). The daemon tells you once per turn. Check "
        f"on it (a mesh message, `children`) or tell the user.",
        "---"])


class StateClock:
    """Refreshes every running session's summary and tells parents of a turn
    to stalled, error or a gone target (claunch-hco3e acceptance 3)."""

    def __init__(self, app, *, poll: float = CLOCK_POLL,
                 summarize_fn: Optional[Callable[..., Optional[dict]]] = None) -> None:
        global latest
        self.app = app
        self.poll = poll
        self.cache = cache_of(app)
        latest = self.cache
        self._summarize = summarize_fn or summarize
        #: What the last daemon saw: read once, so the first pass after a
        #: restart compares against it instead of against nothing.
        self._previous: Dict[str, dict] = {
            name: dict(row, restarted_from=True) for name, row in _load_store().items()
            if isinstance(row, dict)
        }
        self._task = None

    def session_exited(self, session) -> None:
        """``manager.exit_hooks`` entry: an ended session's declaration goes,
        so a later session of the same name does not wait on it.

        A failed, paused or held record keeps it -- the process is meant to
        come back to the same wait (the board keeps its issue in_progress
        for the same reason); :meth:`session_settled` drops it once a person
        ends the record. A daemon restart runs no exit hook (the manager's
        exit funnel returns while it shuts down), so declarations outlive
        restarts as before."""
        if getattr(session, "failed_at", None) or getattr(session, "paused_at", None) \
                or getattr(session, "held_at", None):
            return
        self.session_settled(session)

    def session_settled(self, session) -> None:
        """``manager.settle_hooks`` entry: the record ended for good."""
        name = getattr(getattr(session, "sdef", None), "name", "") or ""
        if name:
            forget(name)

    def _names(self):
        manager = self.app["manager"]
        try:
            return manager.state_lists().names_for(["running", "hold", "failed"])
        except Exception:
            return []

    def scan(self) -> list:
        """One pass (in a worker): ``[(parent, child, kind, row, old)]`` to tell."""
        manager = self.app["manager"]
        due = []
        seen: Dict[str, dict] = {}
        for name in self._names():
            try:
                row = self._summarize(self.app, name)
            except Exception:
                log.debug("session_state: summary of %s failed", name, exc_info=True)
                continue
            old = self.cache.put(name, row)
            if old is None:
                old = self._previous.pop(name, None)
            if row is None:
                continue
            seen[name] = {"state": row.get("state"), "on": row.get("on")}
            kind = transition(old, row)
            if not kind:
                continue
            try:
                parent = str(manager.get(name).sdef.parent or "")
            except Exception:
                parent = ""
            if parent:
                due.append((parent, name, kind, row, old))
        for name in self.cache.names():
            if name not in seen:
                self.cache.put(name, None)
        _save_store(seen)
        return due

    def start(self) -> None:
        import asyncio

        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def shutdown(self) -> None:
        import asyncio
        import contextlib

        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _run(self) -> None:
        import asyncio

        from . import pools

        while True:
            try:
                await asyncio.sleep(self.poll)
                due = await pools.background(self.scan)
                for parent, child, kind, row, old in due:
                    await self._deliver(parent, child, kind, row, old)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("session state clock tick failed")

    async def _deliver(self, parent: str, child: str, kind: str, row: dict,
                       old: Optional[dict]) -> None:
        from .session import delivery_wake

        try:
            session = self.app["manager"].get(parent)
        except Exception:
            return
        if getattr(session, "exited", False):
            return
        try:
            with delivery_wake("notice"):
                await session.deliver(alert_block(child, kind, row, old=old))
            log.info("session state: told %r that %r turned %s", parent, child, kind)
        except Exception:
            log.exception("session state: telling %r about %r failed", parent, child)
