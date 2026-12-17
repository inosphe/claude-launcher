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
    a person owes the next move: a pending shell suggestion, a cflow
    choice whose chooser is the user, or a pinned hold (only a person's
    wake ends it; ``on`` is ``{"kind": "hold", "id": "pinned"}``).
``asleep``
    the session is held (its program was stopped, its conversation, run
    and worktree are kept) and a mesh message wakes it: an idle hold, a
    hand-made unpinned hold, or a record in the restart's restore queue
    (claunch-8f6s2). Nothing has ended.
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
ASLEEP = "asleep"
WAITING = "waiting"
JOB = "job"
WORKING = "working"
HOLDING_RESULT = "holding-result"
STALLED = "stalled"
#: Every value ``state`` takes, in judging order.
STATES = (ERROR, PERSON, ASLEEP, WAITING, JOB, WORKING, HOLDING_RESULT, STALLED)

#: The kinds an ``on`` declaration may name.
ON_KINDS = ("shell", "thread", "session", "issue", "gds6", "window")

LIVE = "live"
GONE = "gone"
UNKNOWN = "unknown"
TARGETS = (LIVE, GONE, UNKNOWN)

#: The kinds of hold :func:`hold_of` tells apart (claunch-8f6s2).
HOLD_IDLE = "idle"
HOLD_PINNED = "pinned"
HOLD_DELAYED = "delayed"
#: How each kind comes back, in the words a parent reads in ``children``.
HOLD_WAKES_ON = {
    HOLD_IDLE: "a mesh message (send) wakes it; it is delivered once the "
               "session is up",
    HOLD_DELAYED: "a mesh message (send) wakes it; it is delivered once the "
                  "session is up (the daemon's restore queue also relaunches it)",
    HOLD_PINNED: "messages queue but do not wake it; a person wakes it with "
                 "'claunch hold <name> --wake' or 'claunch respawn <name>' "
                 "(web: the respawn button on the session row)",
}


def hold_of(sess) -> Optional[dict]:
    """What kind of hold ``sess`` is in, or None when it is not held.

    ``{"kind", "since", "wakes_on", "wakes_on_message", "reason"?}``. The
    kind is read from the state fields: ``hold_pinned_at`` makes a pinned
    hold (``SessionManager.wake_async`` refuses every wake but a manual one,
    claunch-oq0a8), ``delayed_at`` a record the restart's restore queue owns,
    and anything else held is an idle hold. ``reason`` is the one the ender
    gave (``ended_by``: ``idle`` from the idle clock) -- shown, never judged
    on: whether a message wakes it is the pin's question alone.
    """
    if not getattr(sess, "exited", False):
        return None
    held_at = getattr(sess, "held_at", None)
    if not held_at:
        return None
    if getattr(sess, "hold_pinned_at", None):
        kind = HOLD_PINNED
    elif getattr(sess, "delayed_at", None):
        kind = HOLD_DELAYED
    else:
        kind = HOLD_IDLE
    out = {"kind": kind, "since": held_at, "wakes_on": HOLD_WAKES_ON[kind],
           "wakes_on_message": kind != HOLD_PINNED}
    ended_by = getattr(sess, "ended_by", None)
    reason = ended_by.get("reason") if isinstance(ended_by, dict) else None
    if reason:
        out["reason"] = str(reason)
    return out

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
    ``held``, ``held_pinned``, ``person``, ``on_target`` (the declared target's status),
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
    if signals.get("held"):
        # A held session's process is gone on purpose (claunch-8f6s2). A
        # pinned hold waits on a person's wake; any other hold wakes on a
        # mesh message, so it is asleep -- not waiting on anyone, not ended.
        return PERSON if signals.get("held_pinned") else ASLEEP
    if signals.get("on_target") == LIVE or signals.get("on_target") == UNKNOWN \
            or signals.get("run_waiting") or signals.get("window_queued"):
        return WAITING
    if signals.get("window_holding"):
        return JOB
    stall_after = float(signals.get("stall_after") or DEFAULT_STALL_AFTER)
    quiet = signals.get("quiet_for")
    # claunch-0d6c2: a child sitting at a run wait is measured by the wait's
    # own elapsed time (``run_wait_for``, from the cflow2 clock); a session
    # without a run wait by its quiet terminal.
    basis = signals.get("run_wait_for") if signals.get("run_wait_for") is not None else quiet
    if signals.get("busy") or (basis is not None and float(basis) < stall_after):
        if not signals.get("run_finished"):
            return WORKING
    if signals.get("run_finished"):
        return HOLDING_RESULT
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


# --------------------------------------------------------------------------- #
# claunch-0d6c2: the run wait the cflow2 clock last saw, per session
# --------------------------------------------------------------------------- #
#: The cflow2 clock (``cflow2_clock._child_wait_status``) publishes here the
#: run wait a child sits at -- its position and how long the driver has been
#: idle there -- instead of telling the parent itself. This clock judges
#: ``stalled`` from it and sends the one notice.
_run_waits: Dict[str, dict] = {}
_run_waits_lock = threading.Lock()
#: A published wait older than this (the clock stopped) is not used.
RUN_WAIT_TTL = 300.0


def set_run_wait(name: str, info: dict) -> None:
    if not name:
        return
    with _run_waits_lock:
        _run_waits[name] = {**info, "at": time.time()}


def clear_run_wait(name: str, scope: str = "") -> None:
    with _run_waits_lock:
        cur = _run_waits.get(name)
        if cur is not None and (not scope or cur.get("scope") == scope):
            _run_waits.pop(name, None)


#: ``name -> when a window-reclaimed signal asked the stalled clock to start
#: over`` (claunch-0d6c2): the cflow2 clock takes it on its next tick, restarts
#: the idle count for the same wait, so the same event is not told twice.
_run_wait_resets: Dict[str, float] = {}


def request_run_wait_reset(name: str) -> None:
    """Restart the stalled clock of ``name``'s run wait from now (a
    ``window-reclaimed`` signal was sent; the next notice needs a full
    threshold again)."""
    if not name:
        return
    with _run_waits_lock:
        _run_wait_resets[name] = time.time()


def take_run_wait_reset(name: str) -> Optional[float]:
    with _run_waits_lock:
        return _run_wait_resets.pop(name, None)


def has_run_wait_reset(name: str) -> bool:
    with _run_waits_lock:
        return name in _run_wait_resets


def run_wait(name: str, *, now: Optional[float] = None,
             ttl: float = RUN_WAIT_TTL) -> Optional[dict]:
    with _run_waits_lock:
        cur = _run_waits.get(name)
    if not cur:
        return None
    now = time.time() if now is None else now
    if (now - float(cur.get("at") or 0)) > ttl:
        return None
    return dict(cur)


def notify_enabled(sdef=None) -> bool:
    """Whether the default implementation tells a parent at all
    (claunch-0d6c2): daemon config ``notify_parent`` (default true) and the
    session's own ``notify_parent`` (``off`` at spawn)."""
    try:
        from .. import store

        if not store.daemon_config().get("notify_parent", True):
            return False
    except Exception:  # noqa: BLE001 - an unreadable config keeps the default on
        pass
    if getattr(sdef, "notify_parent", True) in (False, "off", "false", "0", 0):
        return False
    return True


#: The cflow2 child-stall settings before claunch-0d6c2. They are no longer
#: read: the daemon warns once at boot and keeps the default on.
LEGACY_STALL_KEYS = ("cflow2_child_stall", "cflow2_child_stall_after")


def warn_legacy_stall_config() -> list:
    """Log a warning for each old ``cflow2_child_stall*`` key still in the
    config; returns the keys found. They do not turn ``notify_parent`` off
    (claunch-0d6c2: a silent revival would surprise a person who set
    ``cflow2_child_stall: false``; the warning says so and names the new
    switch)."""
    try:
        from .. import store

        conf = store.daemon_config()
    except Exception:  # noqa: BLE001
        return []
    found = [k for k in LEGACY_STALL_KEYS if k in conf]
    for key in found:
        log.warning(
            "config key %s is no longer read (claunch-0d6c2): parent notices are "
            "one default implementation now; use 'notify_parent: false' to turn "
            "them off (or spawn with notify_parent: off), and 'session_stall_after' "
            "for the stalled threshold", key)
    return found


def _declared_stall_after(cwd: str, scope: str, base: float) -> float:
    """The stalled threshold a child run declares (``to_parent.stalled.after``),
    else ``base``."""
    try:
        from . import child_signals

        decl = child_signals.to_parent_of(cwd, scope) if cwd else {}
        return child_signals.stalled_after(decl, base)
    except Exception:  # noqa: BLE001 - an unreadable snapshot keeps the default
        return base


def _wait_label(rw: dict) -> str:
    names = [str(x) for x in (rw.get("wait_names") or []) if x]
    if names:
        return ", ".join(names)
    wait = [str(x) for x in (rw.get("wait") or []) if x]
    return ", ".join(wait) or str(rw.get("scope") or "")


def _sender_policy(cwd: str, scope: str) -> dict:
    """The child's ``to_parent`` policy (the default when it declares none)."""
    try:
        from . import child_signals

        return child_signals.sender_policy(
            child_signals.to_parent_of(cwd, scope) if cwd else {})
    except Exception:  # noqa: BLE001
        from . import child_signals

        return child_signals.sender_policy({})


#: (cwd, issue) -> (read_at, labels) for the suppression check: one board
#: ``show`` per issue per TTL, shared by every tick (claunch-0d6c2).
_LABEL_CACHE_TTL = 60.0
_label_cache: Dict[tuple, tuple] = {}
_label_cache_lock = threading.Lock()


def _issue_labels(cwd: str, issue: str) -> Optional[set]:
    """The issue's labels from the board ``cwd`` reads, cached for
    :data:`_LABEL_CACHE_TTL` seconds; None when the board cannot be read
    (the caller then does not suppress: a notice is sent)."""
    key = (str(cwd), str(issue))
    now = time.monotonic()
    with _label_cache_lock:
        hit = _label_cache.get(key)
    if hit is not None and now - hit[0] < _LABEL_CACHE_TTL:
        return hit[1]
    try:
        from .. import milestone

        have = set(milestone._labels(milestone.CliBoard(cwd).show(issue)))
    except Exception:  # noqa: BLE001 - unreadable: tell anyway
        log.info("session_state: labels of %s unread", issue)
        return None
    with _label_cache_lock:
        _label_cache[key] = (now, have)
        while len(_label_cache) > 512:
            _label_cache.pop(next(iter(_label_cache)))
    return have


def forget_labels(cwd: str = "", issue: str = "") -> None:
    """Drop the label cache (tests, and after a label write in-process)."""
    with _label_cache_lock:
        if not cwd and not issue:
            _label_cache.clear()
        else:
            _label_cache.pop((str(cwd), str(issue)), None)


def _suppressed(cwd: str, name: str, rw: dict) -> bool:
    """Whether the child's ``to_parent`` suppresses a stalled notice for the
    wait it sits at: an issue label, the waiting node's name, or a named
    wait."""
    try:
        from . import child_signals

        decl = child_signals.to_parent_of(cwd, rw.get("scope") or name)
        sup = child_signals.sender_policy(decl)["suppress"]
    except Exception:  # noqa: BLE001
        return False
    labels = [str(x) for x in sup.get("labels") or []]
    if labels:
        issue = str(rw.get("issue") or "")
        if issue:
            have = _issue_labels(cwd, issue)
            if have is not None and have & set(labels):
                return True
    names = set(sup.get("nodes") or []) | set(sup.get("on_waits") or [])
    if names:
        here = {str(x) for x in (rw.get("wait_names") or []) + (rw.get("wait") or [])
                + (rw.get("wait_nodes") or []) if x}
        if here & names:
            return True
    return False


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
    hold = hold_of(sess)
    signals["held_pinned"] = bool(hold and hold["kind"] == HOLD_PINNED)
    rw = run_wait(name, now=now)
    if rw is not None and rw.get("wait"):
        scope = str(rw.get("scope") or name)
        pol = _sender_policy(cwd, scope)
        signals["stall_after"] = _declared_stall_after(cwd, scope, signals["stall_after"])
        if pol.get("measure", "run-wait") == "run-wait":
            signals["run_wait_for"] = float(rw.get("idle_for") or 0.0)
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
    if on is None and rw is not None and rw.get("wait"):
        on = {"kind": "run", "id": _wait_label(rw), "scope": str(rw.get("scope") or "")}
        if "run_wait_for" in signals and not _sender_policy(
                cwd, str(rw.get("scope") or name)).get("ignore_screen_only", True):
            quiet = signals.get("quiet_for")
            if quiet is not None:
                signals["run_wait_for"] = min(float(signals["run_wait_for"]), float(quiet))
    decl = declared(name)
    if decl:
        on = {"kind": decl["kind"], "id": decl["id"]}
        if decl.get("note"):
            on["note"] = decl["note"]
        on["declared"] = True
    if on is not None:
        if on.get("kind") != "run":
            on["target"] = resolve(app, on, cwd=cwd)
        if on.get("declared"):
            signals["on_target"] = on["target"]
    if hold is not None and not signals.get("person"):
        # What a held session waits on is its wake (claunch-8f6s2): the
        # parent read ``person`` with ``on: null`` and took an idle-held
        # child for an ended one.
        if hold["kind"] == HOLD_PINNED:
            if on is None:
                on = {"kind": "hold", "id": HOLD_PINNED, "target": LIVE}
            why.append("pinned hold: only a person's wake ends it -- " + hold["wakes_on"])
        else:
            why.append(f"held ({hold['kind']}): asleep, not ended -- " + hold["wakes_on"])
    state = judge(signals)
    if state is None:
        return None
    if state == STALLED:
        if rw is not None and rw.get("wait"):
            why.append(f"run wait {_wait_label(rw)} for {int(signals.get('run_wait_for') or 0)} s")
        elif signals.get("quiet_for") is not None:
            why.append(f"no output for {int(signals['quiet_for'])} s")
    row = {"state": state, "on": on, "why": "; ".join(why)}
    if run_on_driver:
        row["run_on_driver"] = True
    if rw is not None:
        row["run_wait"] = True
        row["run_scope"] = str(rw.get("scope") or "")
        row["run_issue"] = str(rw.get("issue") or "")
    if state == STALLED and rw is not None and _suppressed(cwd, name, rw):
        row["suppressed"] = True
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


def _wait_key(row: Optional[dict]) -> Optional[tuple]:
    """The run wait a summary row sits at, when its ``on`` is one."""
    on = (row or {}).get("on") or {}
    return ("run", on.get("id")) if on.get("kind") == "run" else None


def transition(old: Optional[dict], new: Optional[dict]) -> Optional[str]:
    """What a parent is told about this change, or None.

    ``stalled``/``error`` when the child turned to one of them, and
    ``stalled`` again when it is already stalled and sits at a different
    run wait (one notice per wait, claunch-0d6c2); ``gone`` when the target
    it waits on was there before and is not now -- or, on first sight (a
    daemon restart), when a declared target is already gone;
    ``result-ready`` when a live run finished and holds its result.
    A child that waits or runs a job is never reported stalled: those
    states are judged before stalled. The notice is the one default
    implementation here (:class:`StateClock`); the cflow2 clock no longer
    tells the parent (claunch-tb1ux stood here). A stalled row the child's
    ``to_parent`` suppresses carries ``suppressed``.
    """
    if new is None:
        return None
    state = new.get("state")
    old_state = (old or {}).get("state")
    if state in ALERT_STATES:
        if state == STALLED and new.get("suppressed"):
            return None
        if state != old_state:
            return state
        if state == STALLED and (old or {}).get("suppressed") and not new.get("suppressed"):
            # the suppression lifted (the label went away): the same wait is
            # now a real stall and is told (claunch-0d6c2)
            return state
        if state == STALLED and _wait_key(new) and _wait_key(new) != _wait_key(old):
            return state
    if state == HOLDING_RESULT and old_state != HOLDING_RESULT:
        return "result-ready"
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
    """The child signal block for a state turn (stalled/error/gone): the
    one line ``signal · issue · child · on`` and the state lines."""
    on = row.get("on") or (old or {}).get("on") or {}
    if on.get("kind") == "run":
        target = f"run:{on.get('id')}"
    elif on:
        target = f"{on.get('kind')}:{on.get('id')} ({on.get('target', GONE)})"
    else:
        target = "-"
    issue = str(row.get("run_issue") or row.get("issue") or "")
    line = " · ".join([f"signal: {kind}", f"issue: {issue or '-'}",
                       f"child: {child}", f"on: {target}"])
    return "\n".join([
        "---",
        f"# claunch: child-{kind} -- machine-generated, not typed by the user",
        f"event: child-{kind}",
        line,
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
                child_sess = manager.get(name)
                parent = str(child_sess.sdef.parent or "")
                child_cwd = str(getattr(child_sess.sdef, "cwd", "") or "")
            except Exception:
                parent, child_cwd, child_sess = "", "", None
            if not parent or not notify_enabled(getattr(child_sess, "sdef", None)):
                continue
            from . import child_signals

            child_decl = child_signals.to_parent_of(child_cwd, str(row.get("run_scope") or name))
            try:
                parent_sess = manager.get(parent)
                parent_cwd = str(getattr(getattr(parent_sess, "sdef", None), "cwd", "") or "")
                if not notify_enabled(getattr(parent_sess, "sdef", None)):
                    continue
            except Exception:
                parent_cwd = ""
            parent_decl = child_signals.from_children_of(parent_cwd, parent) if parent_cwd else {}
            if not child_signals.allowed(kind, child_decl, parent_decl):
                continue
            due.append((parent, name, kind, row, old, parent_cwd, parent_decl))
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
                for item in due:
                    await self._deliver(*item)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("session state clock tick failed")

    async def _deliver(self, parent: str, child: str, kind: str, row: dict,
                       old: Optional[dict], parent_cwd: str = "",
                       parent_decl: Optional[dict] = None) -> None:
        from . import child_signals
        from .session import delivery_wake

        try:
            session = self.app["manager"].get(parent)
        except Exception:
            return
        if getattr(session, "exited", False):
            return
        policy = child_signals.receiver_policy(parent_decl or {})
        on = child_signals.run_wait_line(
            [str((row.get("on") or {}).get("id") or "")], str(row.get("run_scope") or ""))
        if (row.get("on") or {}).get("kind") != "run":
            on = ""
        issue = str(row.get("run_issue") or "")
        if policy["deliver"] == "task":
            line = child_signals.signal_summary_line(kind, child, on, issue)
            if child_signals.deliver_task(parent_cwd, parent, policy["task"], kind, child,
                                          on=on, issue=issue, line=line):
                log.info("session state: told %r that %r turned %s (task %s)",
                         parent, child, kind, policy["task"])
                return
            text = child_signals.signal_block(kind, child, on=on, issue=issue,
                                              extra=[f"why: {row.get('why') or '-'}"])
        elif kind in ("stalled", "error", "gone"):
            text = alert_block(child, kind, row, old=old)
        else:
            text = child_signals.signal_block(
                kind, child, on=on, issue=issue,
                extra=[f"why: {row.get('why') or '-'}"])
        try:
            with delivery_wake("notice"):
                await session.deliver(text)
            if kind == "window-reclaimed":
                # the same event must not turn to stalled again at once:
                # restart the same wait's clock (sched th-e8db67 m-33bc4b39)
                request_run_wait_reset(child)
            log.info("session state: told %r that %r turned %s", parent, child, kind)
        except Exception:
            log.exception("session state: telling %r about %r failed", parent, child)
