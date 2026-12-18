"""Watching another session's cflow run: its state, and what a watcher has seen.

Two run formats share one shape here:

- cflow v2 slot ``<cwd>/.cflow2/runs/<scope>`` (:class:`..cflow2.store.RunStore`)
- cflow v1 slot ``<cwd>/.cflow/runs/<scope>`` (:mod:`..cflow.state`, ``engine.status``)

``slot`` answers "where is this run now" and returns a cursor; ``events_since``
answers "what moved since that cursor". The cursor is ``"<run id>:<count>"``:
the run id fences it so a cursor from a finished run is never applied to the
next run that reuses the slot, and the count is the journal position both
formats already keep (:func:`..cflow2.store.RunStore.journal`,
:func:`..journal.read`).

This module is pure reading and composes no delivery; the daemon owns the
subscription record and the terminal write (:mod:`..daemon.cflow_watch`).
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Iterable, List, Optional, Sequence, Tuple

from . import journal as journal_mod
from .cflow import state as v1_state


#: Events a watcher hears by default: a report was filed, a person or a peer
#: is owed a decision, a run ended, or a delegated decision moved. Node
#: transitions (``entered``/``left``) are deliberately outside it — a long run
#: would fill the watcher's terminal, and the pull side (``slot``) shows them
#: on demand.
#:
#: The names are the ones the two runtimes actually emit, not the status names
#: they lead to (``cflow2/runtime.py`` ``emit`` calls, ``cflow/engine.py``
#: ``state_mod.journal`` calls). v2 has one ``waiting`` event whose ``kind``
#: says why (``choose``/``ask`` are gates; ``pause``/``loop_limit``/``visit``
#: are not — :data:`GATE_WAITING`), and no ``failed`` event: a failed end comes
#: as ``done`` with ``ok: false`` plus ``verify_failed``/``delegate_failed``.
DEFAULT_KINDS: Tuple[str, ...] = (
    "reported",
    "done",
    "aborted",
    "select_held",
    "waiting",
    "ask_routed",
    "ask_timeout",
    "ask_answered",
    "ask_withdrawn",
    "round_requested",
    "delegate_failed",
    "verify_failed",
    "started",
    "step_report",
    "step_completed",
    "gate_wait",
    "select_presented",
    "checklist_presented",
    "timer_presented",
    "ask_escalated",
    "ask_declined",
    "ask_deferred",
    "sub_ended",
    "published",
)

#: The ``kind`` values of the v2 ``waiting`` event that mean "someone must
#: decide". The rest are pacing, and a watcher that asked for gates only should
#: not hear them.
GATE_WAITING = ("choose", "ask")

#: A hard ceiling on events carried by one delivery. The watcher reads the run
#: itself for the rest (``events_since`` with the returned cursor).
BATCH_LIMIT = 40

#: Run states no later event will follow. The board announces the transition
#: once, because a run that ends without filing a report is exactly the case a
#: supervisor misses.
TERMINAL_STATUSES = ("done", "aborted", "failed")


def token(cwd: str, scope: str) -> str:
    """A cheap change token for a slot: what the daemon compares per tick.

    Reading a run means decoding a whole checkpoint (``RunStore.journal``), so
    the board asks this first: nothing moved means no read at all. It covers
    every file the two runtimes write for one run — the v2 checkpoint and its
    legacy pair, and the v1 state and journal.
    """
    from .cflow2 import store as v2_store

    st = v2_store.RunStore(cwd, scope)
    paths = [st.checkpoint_path if st.checkpoint_path.exists() else st.state_path,
             st.journal_path]
    try:  # a v2 scope ("<session>@<daemon>") is not a valid v1 scope name
        paths += [v1_state._state_path(cwd, scope), v1_state.journal_path(cwd, scope)]
    except Exception:  # noqa: BLE001 - no v1 slot by that name
        pass
    parts: List[str] = []
    for path in paths:
        try:
            info = path.stat()
        except OSError:
            parts.append("-")
            continue
        parts.append(f"{info.st_mtime_ns}:{info.st_size}")
    return "|".join(parts)


def _v2_position(st, state: dict) -> Tuple[List[str], List[str]]:
    """``(current, owed)`` of a v2 run: the titles of its active nodes, and
    what a person owes it (a user choice, an approval). Shared by the watch
    read (:func:`_v2_slot`) and the id lookup (:func:`find_runs`)."""
    from .cflow2 import ir as v2_ir, runtime as v2_runtime, store as v2_store

    current: List[str] = []
    owed: List[str] = []
    try:
        chart = st.load_chart()
    except Exception:  # noqa: BLE001 - a readable run still answers
        chart = None
    for iid in state.get("active") or []:
        rec = (state.get("inst") or {}).get(iid) or {}
        title = str(rec.get("node") or "")
        if chart is not None:
            try:
                node = chart.node(rec.get("node"))
                title = str(node.get("title") or node.label or node.id)
            except Exception:  # noqa: BLE001
                pass
        if title:
            current.append(title)
        if chart is not None and rec.get("await") == v2_runtime.AW_CHOOSE:
            try:
                node = chart.node(rec.get("node"))
            except Exception:  # noqa: BLE001
                continue
            # Read through ``ir.chooser_set``, not the raw property: a
            # definition that spells ``chooser: [user, parent]`` (or
            # ``[user]``) is a list, and comparing it to the string "user"
            # reads every list as "not the person's" (claunch-rbn72.3).
            if v2_ir.CHOOSER_USER in v2_ir.chooser_set(node):
                owed.append(f"choose: {title}")
    for approval in state.get("approvals") or []:
        kind = str(approval.get("kind") or "")
        # A run the store took back from corruption holds itself
        # (``store.RunStore._recover``): the record's ``kind`` is the generic
        # hold kind, and the monitor it names is what makes it not a gate.
        if approval.get("monitor") == v2_store.RECOVERY_MONITOR:
            continue
        owed.append(f"{kind}: {approval.get('label') or approval.get('node') or ''}".strip())
    return current, owed


def _v2_slot(cwd: str, scope: str) -> Optional[dict]:
    from .cflow2 import store as v2_store

    st = v2_store.RunStore(cwd, scope)
    if not st.exists():
        return None
    state = st.load_state()
    events = st.journal()
    run = state.get("run_id")
    current, owed = _v2_position(st, state)
    return {
        "version": 2,
        "session": v2_store.session_of(scope) or scope,
        "scope": scope,
        "cwd": cwd,
        "run": run,
        "workflow": state.get("workflow"),
        "status": state.get("status"),
        "current": current,
        "owed": owed,
        "updated": state.get("updated"),
        "entered_at": _entered_at(state),
        "cursor": f"{run}:{len(events)}",
        "events": events,
    }


def _entered_at(state: dict) -> Optional[float]:
    best: Optional[float] = None
    for iid in state.get("active") or []:
        rec = (state.get("inst") or {}).get(iid) or {}
        at = rec.get("entered_at")
        if isinstance(at, (int, float)) and not isinstance(at, bool):
            best = at if best is None else min(best, at)
    return best


def _v1_slot(cwd: str, scope: str) -> Optional[dict]:
    from .cflow import engine as v1_engine

    resolved = v1_state.resolve_cwd(cwd)
    try:
        known = v1_state.scopes_in(resolved)
    except Exception:  # noqa: BLE001
        return None
    if scope not in known:
        return None
    payload = v1_engine.status(resolved, scope=scope)
    run = payload.get("run")
    if payload.get("status") == "idle" and not payload.get("pending_start"):
        return None
    events = journal_mod.read(v1_state.journal_path(resolved, scope))
    owed: List[str] = []
    status = str(payload.get("status") or "")
    if status in ("waiting_approval", "waiting_selection"):
        owed.append(f"{status}: {payload.get('title') or payload.get('step_id') or ''}".strip())
    return {
        "version": 1,
        "session": payload.get("scope") or scope,
        "scope": scope,
        "cwd": resolved,
        "run": run,
        "workflow": payload.get("workflow"),
        "status": status,
        "current": [str(payload.get("title") or payload.get("step_id") or "")],
        "owed": owed,
        "updated": payload.get("started_at"),
        "entered_at": None,
        "cursor": f"{run}:{len(events)}",
        "events": events,
    }


def slot(cwd: str, scope: str) -> Optional[dict]:
    """One run's compact state, or None when the slot holds no live run.

    v2 is looked for first: a session drives one format at a time, and a v1
    slot next to a v2 one is a leftover (the v1 tools refuse it too).
    """
    found = _v2_slot(cwd, scope)
    if found is not None:
        return _compact(found)
    found = _v1_slot(cwd, scope)
    return _compact(found) if found is not None else None


def _compact(found: dict) -> dict:
    out = {k: v for k, v in found.items() if k != "events"}
    return out


def _parse_cursor(cursor: str) -> Tuple[str, int]:
    run, _, count = str(cursor or "").rpartition(":")
    if not run or not count.isdigit():
        return "", 0
    return run, int(count)


def _detail(event: dict) -> str:
    bits = []
    for key in ("node", "step", "instance", "kind", "ask", "label", "outcome",
                "status", "option", "reason"):
        value = event.get(key)
        if value not in (None, ""):
            bits.append(f"{key}={value}")
    return " ".join(bits)


#: Journal events that settle a gate, read past ``kinds`` so a watcher told
#: "this gate closed" also hears how (claunch-xznwr). ``selected`` is a
#: choice taken, ``ask_*`` an ask settled; a ``left`` with ``why: timeout``
#: is an enclosing ``timeout`` that cancelled the wait -- the closure-choice
#: of th-1a6429 closed that way and nothing told the parent.
CLOSING_EVENTS = ("ask_answered", "ask_timeout", "ask_withdrawn", "selected")

#: The ``why`` of a ``left`` that a ``concurrent`` block wrote when it settled
#: and dropped its other branches (``runtime._par_child_done``:
#: ``concurrent settled (<settle>)``; journals written before the ``par``
#: rename say ``par settled (<settle>)``).
#: A gate inside a dropped branch closes with this and no ``ask_*`` event --
#: ``ask_withdrawn`` is written only while mesh responders are still owed, so a
#: user-only ask leaves nothing else behind (claunch-p332n).
PAR_SETTLED = ("par settled", "concurrent settled")


def _closure(record: dict) -> str:
    node = str(record.get("node") or record.get("step") or record.get("instance") or "?")
    name = str(record.get("event") or "")
    if name == "ask_answered":
        by = f" by {record.get('by')}" if record.get("by") else ""
        return f"{node} answered {record.get('decision') or '?'}{by}"
    if name == "ask_timeout":
        return f"{node} ask timed out"
    if name == "ask_withdrawn":
        why = f": {record.get('reason')}" if record.get("reason") else ""
        return f"{node} ask withdrawn{why}"
    if name == "selected":
        by = f" by {record.get('by')}" if record.get("by") not in (None, "") else ""
        return f"{node} picked {record.get('option') or '?'}{by}"
    if name == "left" and str(record.get("why") or "").startswith(PAR_SETTLED):
        return f"{node} closed: another branch settled first"
    return f"{node} cancelled by timeout"


def _open_gates(events: Sequence[dict]) -> set:
    """Instances whose gate (``waiting`` of a :data:`GATE_WAITING` kind) opened
    in ``events`` and has not been settled or left there."""
    opened: set = set()
    for record in events:
        name = str(record.get("event") or "")
        iid = record.get("instance")
        if name == "waiting" and record.get("kind") in GATE_WAITING:
            opened.add(iid)
        elif name in _SETTLING:
            opened.discard(iid)
    return opened


def closures_in(events: Sequence[dict], before: Sequence[dict] = ()) -> List[str]:
    """How gates were settled in ``events``, oldest first.

    A timeout cancels a whole stack of nodes in one stroke (each emits
    ``left why=timeout`` at the same instant); only the first -- the
    innermost, the wait itself -- is named.

    A ``par`` that settles drops its other branches the same way, with
    ``why: par settled (...)`` on every node below them. Most of those are not
    gates, so one is named only when its instance has a gate open: opened in
    ``events``, or in ``before`` (the journal ahead of ``events``) and still
    open at its end.
    """
    out: List[str] = []
    prev_timeout_at = None
    gates = _open_gates(before)
    for record in events:
        name = str(record.get("event") or "")
        at = record.get("ts") or record.get("at")
        iid = record.get("instance")
        if name == "waiting" and record.get("kind") in GATE_WAITING:
            gates.add(iid)
        was_open = iid in gates
        if name in _SETTLING:
            gates.discard(iid)
        if name == "left" and record.get("why") == "timeout":
            if prev_timeout_at is None or prev_timeout_at != at:
                out.append(_closure(record))
            prev_timeout_at = at
            continue
        prev_timeout_at = None
        if name in CLOSING_EVENTS:
            out.append(_closure(record))
        elif (name == "left" and was_open
              and str(record.get("why") or "").startswith(PAR_SETTLED)):
            out.append(_closure(record))
    return out


#: Events that end the wait of the instance they name: a choice taken, an ask
#: answered or withdrawn, or the node left (done or cancelled). ``ask_timeout``
#: is not one -- a timed-out ask may move on to the next responder group and
#: still be owed.
_SETTLING = ("selected", "ask_answered", "ask_withdrawn", "left")


def settled_gates(events: Sequence[dict], label) -> List[Tuple[int, str]]:
    """The person gates in ``events`` that opened and are already closed.

    Each is ``(index of its opening, label(kind, opening record))``, oldest
    first. A person gate opens as ``waiting`` with ``kind: choose`` and a
    ``chooser`` a person may answer (``ir.chooser_name`` says ``user``), or
    with ``kind: ask``; it closes with a :data:`_SETTLING` event on the same
    instance. A gate still open is not in the answer.

    A watcher that first meets a run after such a gate came and went has no
    owed set to diff against -- this is what it would have seen
    (claunch-xznwr.1).
    """
    opened: dict = {}
    out: List[Tuple[int, str]] = []
    for index, record in enumerate(events):
        name = str(record.get("event") or "")
        iid = record.get("instance")
        if name == "waiting":
            kind = record.get("kind")
            if kind == "ask" or (kind == "choose" and record.get("chooser") == "user"):
                opened[iid] = (index, str(kind), record)
            continue
        if name in _SETTLING and iid in opened:
            index0, kind, rec = opened.pop(iid)
            out.append((index0, label(kind, rec)))
    out.sort()
    return out


def v2_settled_gates(cwd: str, scope: str) -> Optional[dict]:
    """:func:`settled_gates` of a v2 slot, named as :func:`slot` names its owed
    items (``choose: <title>`` / ``ask: <label>``), with the run id.

    None when the slot holds no v2 run (v1 journals no gate opening).
    """
    from .cflow2 import runtime as v2_runtime, store as v2_store

    st = v2_store.RunStore(cwd, scope)
    if not st.exists():
        return None
    state = st.load_state()
    try:
        chart = st.load_chart()
    except Exception:  # noqa: BLE001 - node ids still name the gates
        chart = None

    def label(kind: str, rec: dict) -> str:
        node_id = rec.get("node")
        text = str(node_id or "")
        if chart is not None:
            try:
                node = chart.node(node_id)
                if kind == "ask":
                    text = str(v2_runtime.shown_label(chart, node) or text)
                else:
                    text = str(node.get("title") or node.label or node.id)
            except Exception:  # noqa: BLE001
                pass
        return f"{kind}: {text}".strip()

    return {"run": state.get("run_id"), "gates": settled_gates(st.journal(), label)}


def reading(cwd: str, scope: str, cursor: str,
            kinds: Optional[Iterable[str]] = None) -> dict:
    """Everything one tick needs about a slot: what moved, and where it stands.

    ``events``/``cursor`` answer "what moved since that cursor"; ``run``,
    ``status`` and ``owed`` answer "where is it now" so the caller can announce
    a run that ended or a gate that opened even when the journal recorded no
    event for it (v1 does not journal a gate; v2 records approvals in state).
    ``token`` is the change token the cursor was read at, for the next tick to
    skip a slot nothing touched. ``present`` is False when the slot holds no
    live run.

    The returned cursor names the journal position just past the last event
    *sent*, so a truncated batch (``BATCH_LIMIT``) leaves the rest for the
    next call instead of skipping it. Events filtered out by ``kinds`` are
    still stepped over — and the cursor is returned even when nothing matched,
    so a quiet run costs one read, not one read per tick.
    """
    found = _v2_slot(cwd, scope) or _v1_slot(cwd, scope)
    if found is None:
        return {"events": [], "closures": [], "cursor": cursor, "run": None,
                "status": None, "owed": [], "current": [], "token": token(cwd, scope),
                "present": False}
    wanted = frozenset(kinds) if kinds is not None else frozenset(DEFAULT_KINDS)
    gates_only = kinds is None
    events: List[dict] = found["events"]
    run, count = _parse_cursor(cursor)
    if not run or run != str(found.get("run")) or count > len(events):
        count = 0
    selected: List[dict] = []
    pos = count
    for index in range(count, len(events)):
        record = events[index]
        pos = index + 1
        name = str(record.get("event") or "")
        if name not in wanted:
            continue
        if name == "waiting" and gates_only and record.get("kind") not in GATE_WAITING:
            continue
        selected.append({
            "event": name,
            "at": record.get("at") or record.get("ts"),
            "detail": _detail(record),
            "node": record.get("node") or record.get("step"),
        })
        if len(selected) >= BATCH_LIMIT:
            break
    return {
        "events": selected,
        # every event stepped over this read, whatever ``kinds`` kept
        "closures": closures_in(events[count:pos], events[:count]),
        "cursor": f"{found.get('run')}:{pos}",
        "run": found.get("run"),
        "status": found.get("status"),
        "owed": list(found.get("owed") or []),
        "current": list(found.get("current") or []),
        "token": token(cwd, scope),
        "present": True,
    }


def events_since(cwd: str, scope: str, cursor: str,
                 kinds: Optional[Iterable[str]] = None) -> Tuple[List[dict], str]:
    """``(events, cursor)`` — the reading's two delivery fields."""
    found = reading(cwd, scope, cursor, kinds)
    return found["events"], found["cursor"]


def line_events(lines: Sequence[str]) -> List[str]:
    """The events a watch block's lines carry, for the delivery strategy
    (claunch-2ybw3.7; ``notice_delivery.kinds.cflow_watch.immediate_on``):
    ``gate`` (a person became owed), ``ended`` (the run ended or went away,
    the session behind it exited or is gone), ``gate_closed`` and ``event``
    (a journal event). Read from the lines the daemon's watch board writes
    (``daemon/cflow_watch.py`` ``_lines``)."""
    out: List[str] = []
    for line in lines:
        if " gate closed: " in line:
            kind = "gate_closed"
        elif " gate: " in line:
            kind = "gate"
        elif (" run ended: " in line or " run is gone:" in line
              or " session exited:" in line or " is gone: " in line):
            kind = "ended"
        else:
            kind = "event"
        if kind not in out:
            out.append(kind)
    return out


def compose_block(watcher: str, lines: Sequence[str]) -> str:
    """One fyi block for a watcher: the frame the protocol tells it to trust."""
    head = [
        "---",
        "# claunch cflow: watch -- machine-generated, not typed by the user",
        f"watcher: {watcher}",
        f"events: {len(lines)}",
    ]
    body = [f"- {line}" for line in lines]
    tail = [
        "protocol: these are state changes of runs you asked to watch ("
        "`subscriptions` lists them; `runs` reads one now). Your own workflow "
        "decides what to do with them; a run that ended is not an answer.",
        "---",
    ]
    return "\n".join(head + body + tail)


def may_watch(descendant, connected, target: str, self_name: str) -> bool:
    """Whether ``self_name`` may read/subscribe to ``target``.

    Two relations qualify (the design's D1): the target is in the watcher's
    own subtree (``descendant(handle)``), or the two are connected in the
    mesh (``connected(handle)``). Everything else is refused, including
    ``self`` — watching yourself is what ``flow_status`` already does.
    """
    if not target or target == self_name:
        return False
    try:
        if descendant(target):
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        return bool(connected(target))
    except Exception:  # noqa: BLE001
        return False


# -- find a run by its id (claunch-ovb96) -----------------------------------
#
# ``runs`` needs the session's name. A person -- or a scheduler reading the
# person's screen -- often has only an id: the claunch run id the dashboard
# shows (``20261211-044139-be2864``), or the gds6 run id a workflow carries in
# its inputs or journal (``run.8e95b82dbe77``). :func:`find_runs` walks the
# directories the daemon knows and answers which run that is.
#
# Every cost has a constant ceiling, because the daemon answers this inside a
# web request (claunch-3gvfu: a 45 s rebuild cut the request off). A run id is
# matched against the live run's id and the archive directory names only (an
# archived run is filed under its id, ``RunStore.archive``), so it reads no
# journal. A gds6 id reads the inputs and the last FIND_JOURNAL_EVENTS events
# of each run, and of the FIND_ARCHIVES latest archived runs per slot.
# Whatever a ceiling left unread is named in ``truncated``.

#: Journal events read from the end of each run for a gds6 id.
FIND_JOURNAL_EVENTS = 2000
#: Archived runs per slot whose contents a gds6 id is searched in (the
#: latest ones; a run id is matched against every archive's name).
FIND_ARCHIVES = 20
#: Wall-clock budget of one lookup. Directories left when it runs out are
#: skipped and named in ``truncated``.
FIND_BUDGET_SECONDS = 10.0

#: The prefix of a gds6 run id.
GDS6_RUN_PREFIX = "run."

#: Bytes read from the end of the gds6 CLI call record for a gds6 id
#: (claunch-ovb96.3): the file only grows, so it is read from its end.
FIND_CLI_TAIL_BYTES = 4 * 1024 * 1024

#: The suffix an archive directory is renamed with when it is quarantined by
#: hand (``.cflow2/archive/s995/20261010-093442-0808f5-corrupt``). Such a
#: directory is not a run any more: the lookup skips it (claunch-ovb96.3).
QUARANTINE_SUFFIX = "-corrupt"

#: Characters that continue an id: a token boundary is any other character.
_ID_CHAR = r"A-Za-z0-9_\-"

NOT_HERE = "not on this daemon"


def query_kind(query: str) -> str:
    """``gds6_run`` for a gds6 run id (``run.<hex>``), else ``run_id``."""
    return "gds6_run" if str(query or "").startswith(GDS6_RUN_PREFIX) else "run_id"


def token_pattern(query: str) -> "re.Pattern[str]":
    """``query`` as a whole token: ``run.8e95b8`` must not match inside
    ``run.8e95b82dbe77``. A dot after it ends the token only when no id
    character follows (``run.ab.`` at the end of a sentence still matches)."""
    return re.compile(
        rf"(?<![{_ID_CHAR}.]){re.escape(query)}(?![{_ID_CHAR}]|\.[{_ID_CHAR}])")


def _archive_groups(cwd: str) -> dict:
    """This daemon's archived runs in ``cwd``, by slot name: ``{scope:
    [run dirs, oldest first]}``. Read from ``.cflow2/archive/`` itself, the
    layout :meth:`..cflow2.store.RunStore.archive` writes (one directory per
    slot, one per run, named by the run id: name order is start order)."""
    from .cflow2 import store as v2_store

    root = v2_store.resolve_cwd(cwd) / v2_store.BASE_DIR / "archive"
    out: dict = {}
    try:
        slots = [p for p in root.iterdir() if p.is_dir() and not p.is_symlink()]
    except OSError:
        return out
    for slot in slots:
        if not v2_store.is_own(slot.name):
            continue
        try:
            runs = sorted(p for p in slot.iterdir()
                          if p.is_dir() and not p.name.endswith(QUARANTINE_SUFFIX))
        except OSError:
            continue
        if runs:
            out[slot.name] = runs
    return out


#: A whole claunch run id (``runtime`` builds it: UTC stamp + 6 hex).
_RUN_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")


def _archive_is(name: str, run_id: str) -> bool:
    """An archive directory holds ``run_id``: named by it, or by it plus the
    ``-<n>`` the store adds when the name was taken (``RunStore.archive``).
    The suffix is read only after a whole run id: ``20261211-044139`` must
    not take ``20261211-044139-123456`` (an all-digit hex part) for a copy."""
    if name == run_id:
        return True
    head, _, n = name.rpartition("-")
    return head == run_id and n.isdigit() and bool(_RUN_ID.fullmatch(run_id))


def _last_line(events: Sequence[dict]) -> Optional[dict]:
    if not events:
        return None
    last = events[-1]
    return {"ts": last.get("ts"), "event": last.get("event"), "detail": _detail(last)}


def _found(st, state: dict, *, cwd: str, scope: str, archived: Optional[str],
           where: List[str], tail: Sequence[dict]) -> dict:
    from .cflow2 import store as v2_store

    try:
        current, owed = _v2_position(st, state)
    except Exception:  # noqa: BLE001 - the identity still answers
        current, owed = [], []
    return {
        "session": v2_store.session_of(scope) or scope,
        "scope": scope,
        "cwd": cwd,
        "run": state.get("run_id"),
        "workflow": state.get("workflow"),
        "status": state.get("status"),
        "round": state.get("round"),
        "active": list(state.get("active") or []),
        "current": current,
        "owed": owed,
        "updated": state.get("updated"),
        "archived": archived,
        "matched": where,
        "last": _last_line(tail),
    }


def _search_run(st, pattern, limit: int) -> Tuple[Optional[dict], List[str], List[dict], bool]:
    """Where ``pattern`` occurs in one run: ``(state, places, tail, cut)``.
    ``cut`` is true when the journal holds more than ``limit`` events."""
    state = st.load_state()
    places: List[str] = []
    inputs = (state.get("data") or {}).get("inputs")
    if inputs and pattern.search(json.dumps(inputs, ensure_ascii=False, default=str)):
        places.append("inputs")
    tail = st.journal_tail(limit + 1) if limit > 0 else []
    cut = len(tail) > limit
    if cut:
        tail = tail[1:]
    for event in tail:
        if pattern.search(json.dumps(event, ensure_ascii=False, default=str)):
            places.append("journal")
            break
    return state, places, tail, cut


def _cli_tail(path, limit: int) -> Tuple[List[bytes], bool]:
    """The whole lines in the last ``limit`` bytes of ``path``, and whether
    the file holds more before them. Seeks to the tail: the file is never read
    whole. A missing file is no lines."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return [], False
    start = max(0, size - max(0, int(limit)))
    with open(path, "rb") as f:
        # One byte before the tail says whether its first line is whole.
        f.seek(max(0, start - 1))
        data = f.read(size - max(0, start - 1))
    if start > 0:
        whole_first = data[:1] == b"\n"
        data = data[1:]
        if not whole_first:
            data = data.split(b"\n", 1)[1] if b"\n" in data else b""
    return [line for line in data.split(b"\n") if line.strip()], start > 0


def _cli_calls(path, query: str, limit: int) -> Tuple[List[dict], int, bool]:
    """The gds6 CLI calls (claunch-ovb96.3, ``milestone_gds6.record_call``)
    on run ``query`` in the record's tail, one match per (session, milestone,
    cwd): ``(matches, lines read, cut)``. A line that does not parse -- a
    write cut short -- is skipped."""
    lines, cut = _cli_tail(path, limit)
    groups: dict = {}
    for line in lines:
        try:
            row = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(row, dict) or row.get("run") != query:
            continue
        key = (row.get("session"), row.get("milestone"), row.get("cwd"))
        found = groups.get(key)
        if found is None:
            found = groups[key] = {
                "session": row.get("session"), "scope": None, "cwd": row.get("cwd"),
                "run": None, "workflow": None, "status": None, "round": None,
                "active": [], "current": [], "owed": [], "updated": None,
                "archived": None, "matched": ["gds6-cli"], "last": None,
                "gds6_run": query, "milestone": row.get("milestone"),
                "frame": None, "calls": 0}
        found["calls"] += 1
        found["frame"] = row.get("frame") or found["frame"]
        found["updated"] = row.get("ts")
        found["last"] = {"ts": row.get("ts"), "event": f"gds6 {row.get('op')}",
                         "detail": f"exit {row.get('exit')}"}
    return list(groups.values()), len(lines), cut


def find_runs(cwds: Iterable[str], query: str, *,
              journal_events: Optional[int] = None,
              archives: Optional[int] = None,
              budget: Optional[float] = None,
              clock=time.monotonic,
              cli_calls=None,
              cli_tail_bytes: Optional[int] = None) -> dict:
    """The cflow2 runs of ``cwds`` that ``query`` names. Read-only.

    ``query`` is a claunch run id (matched exactly against each slot's run
    and its archives' names) or a gds6 run id ``run.<id>`` (matched as a
    whole token in a run's inputs and its journal's last events). Only this
    daemon's slots are read (:func:`..cflow2.store.is_own`).

    The answer always carries ``searched`` -- the directories and slots read --
    so an empty ``matches`` says what "not found" covered, and ``truncated``
    names every run or directory a ceiling left unread.

    A gds6 id is also looked up in the gds6 CLI call record ``cli_calls``
    (default :func:`..milestone_gds6.cli_calls_path`): a design, wait or
    retry called from a shell outside any run (claunch-ovb96.3). Those
    matches carry ``matched: ["gds6-cli"]``, the calling session, the
    milestone and frame, and no cflow2 run.
    """
    from .cflow2 import store as v2_store

    query = str(query or "").strip()
    kind = query_kind(query)
    limit = FIND_JOURNAL_EVENTS if journal_events is None else int(journal_events)
    keep = FIND_ARCHIVES if archives is None else int(archives)
    deadline = clock() + (FIND_BUDGET_SECONDS if budget is None else float(budget))
    pattern = token_pattern(query) if kind == "gds6_run" else None
    dirs = sorted({str(c) for c in cwds if c})
    matches: List[dict] = []
    truncated: List[dict] = []
    read_dirs: List[str] = []
    scopes_read = 0
    archives_read = 0
    for index, cwd in enumerate(dirs):
        if clock() >= deadline:
            truncated.append({"why": "time budget", "budget_s": budget if budget is not None
                              else FIND_BUDGET_SECONDS, "skipped_dirs": dirs[index:]})
            break
        read_dirs.append(cwd)
        try:
            scopes = v2_store.list_scopes(cwd)
        except Exception as exc:  # noqa: BLE001 - one unreadable directory
            truncated.append({"cwd": cwd, "why": f"unreadable: {exc}"})
            continue
        live = [scope for scope in scopes if v2_store.is_own(scope)]
        groups = _archive_groups(cwd)
        scopes_read += len(set(live) | set(groups))
        for scope in live:
            st = v2_store.RunStore(cwd, scope)
            try:
                if kind == "run_id":
                    state = st.load_state()
                    if state.get("run_id") == query:
                        matches.append(_found(st, state, cwd=cwd, scope=scope, archived=None,
                                              where=["run_id"], tail=st.journal_tail(1)))
                    continue
                state, places, tail, cut = _search_run(st, pattern, limit)
                if cut:
                    truncated.append({"cwd": cwd, "scope": scope, "run": state.get("run_id"),
                                      "why": f"journal read from its last {limit} events"})
                if places:
                    matches.append(_found(st, state, cwd=cwd, scope=scope, archived=None,
                                          where=places, tail=tail))
            except Exception as exc:  # noqa: BLE001 - one unreadable run
                truncated.append({"cwd": cwd, "scope": scope, "why": f"unreadable: {exc}"})
        # Archives are listed from the archive root itself: a slot whose last
        # run was archived holds no live run and is not in list_scopes.
        for scope, paths in sorted(groups.items()):
            if kind == "run_id":
                chosen = [p for p in paths if _archive_is(p.name, query)]
            else:
                if len(paths) > keep:
                    truncated.append({"cwd": cwd, "scope": scope,
                                      "why": f"{len(paths) - keep} older archived runs not read "
                                             f"(the latest {keep} were)"})
                chosen = paths[-keep:] if keep > 0 else []
            for path in chosen:
                old = v2_store.RunStore(cwd, scope)
                old.dir = path
                archives_read += 1
                try:
                    if kind == "run_id":
                        matches.append(_found(old, old.load_state(), cwd=cwd, scope=scope,
                                              archived=str(path), where=["archive"],
                                              tail=old.journal_tail(1)))
                        continue
                    old_state, places, tail, cut = _search_run(old, pattern, limit)
                except Exception as exc:  # noqa: BLE001 - one unreadable archive
                    truncated.append({"cwd": cwd, "scope": scope, "archived": str(path),
                                      "why": f"unreadable: {exc}"})
                    continue
                if cut:
                    truncated.append({"cwd": cwd, "scope": scope, "archived": str(path),
                                      "why": f"journal read from its last {limit} events"})
                if places:
                    matches.append(_found(old, old_state, cwd=cwd, scope=scope,
                                          archived=str(path), where=places, tail=tail))
    cli_lines = 0
    if kind == "gds6_run":
        if cli_calls is None:
            from .milestone_gds6 import cli_calls_path

            cli_calls = cli_calls_path()
        tail = FIND_CLI_TAIL_BYTES if cli_tail_bytes is None else int(cli_tail_bytes)
        try:
            found, cli_lines, cut = _cli_calls(cli_calls, query, tail)
        except OSError as exc:
            truncated.append({"cli_calls": str(cli_calls), "why": f"unreadable: {exc}"})
        else:
            matches.extend(found)
            if cut:
                truncated.append({"cli_calls": str(cli_calls),
                                  "why": f"gds6 CLI record read from its last {tail} bytes"})
    searched = {"dirs": len(read_dirs), "cwds": read_dirs, "scopes": scopes_read,
                "archives": archives_read, "cli_calls": cli_lines}
    answer = {"query": query, "kind": kind, "matches": matches,
              "on_this_daemon": bool(matches), "searched": searched, "truncated": truncated}
    if not matches:
        answer["why"] = (
            f"{NOT_HERE}: no cflow2 run here has {query!r} "
            f"({'as its run id or an archive name' if kind == 'run_id' else 'in its inputs or journal, nor the gds6 CLI call record'}); "
            f"read {len(read_dirs)} of {len(dirs)} directories, {scopes_read} slots, "
            f"{archives_read} archived runs. A run in a directory no live session or "
            "sessionless run of this daemon holds is not searched"
            + ("; some reads were cut short, see truncated" if truncated else ""))
    return answer
