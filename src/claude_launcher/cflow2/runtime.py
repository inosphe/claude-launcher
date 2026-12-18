"""The cflow v2 interpreter (``docs/cflow-v2.md`` section 4).

A run is the chart snapshot (``chart.json``) plus a state document
(``state.json``) holding *instances*: one record per entered node that has not
finished yet. The same IR node can have several live instances at once (a
parallel ``foreach``, ``group`` members), so instances are named
``<node id>@<n>`` and carry their own environment (``item``, ``prev``, the
``params`` of the procedure they run in).

Instances that wait on the outside are the *active configuration*:

=============  ==============================================================
await          completed by
=============  ==============================================================
``task``       :func:`report`
``choose``     :func:`select`
``wait``       :func:`wait_tick` (time or probe)
``delegation`` :func:`delegate_submit` (or a dispatcher, later)
``pause``      :func:`wait_tick` (a loop's ``every`` between iterations)
``limit``      :func:`extend_loop` (a loop at its ``max``; the run is
               ``waiting_approval`` with reason ``loop_limit``; extend it
               or reset its count), :func:`self_extend_loop` (the run's
               driver opens it by one iteration, only when the loop's
               declared ``self_answer`` check exits 0) or
               :func:`extend_visits` (a node entered more than the chart's
               ``max_visits`` times; reason ``visit_limit``)
``approval``   an ask's answer (:func:`approve`, :func:`answer`)
``verifying``  a background ``verify`` of an ``ok`` report
=============  ==============================================================

What holds what (``docs/cflow-v2.md`` 4.2): a halting monitor holds the WHOLE
run -- no report, select, fork, delegation result, answer or time-based move
applies until a person resumes it (:func:`release_halt`); a result a daemon
executor brings in meanwhile is kept and applied on resume. An ask holds only
its own task instance, a loop or visit limit only that loop or node instance;
the rest of the run moves on.

Everything else is completed by the engine from its children (``advance``).

Semantics this module fixes where the spec leaves room (also listed in the
report that introduced it):

- Outcome propagation: ``ok`` continues a ``seq``; any other outcome stops it
  and becomes the seq's outcome, so it travels up to the nearest ``try`` whose
  ``catch`` names it (``*`` catches anything). ``raise X`` finishes the
  control node with outcome ``X``. ``fail`` is always an acceptable reported
  outcome, declared or not.
- ``loop`` while checks its guard before each iteration, ``until`` after each
  (the body runs at least once). ``max`` counts iterations of one entry of the
  loop; reaching it with the guard still asking for more puts the run in
  ``waiting_approval`` (``loop_limit``). ``retry`` does not stop for approval:
  exhausting ``max`` attempts finishes the retry with the last attempt's
  outcome (``fail`` if the attempt was ``ok`` but ``until`` did not hold). A
  ``foreach`` over more items than ``max`` stops for approval at item max+1
  (parallel: before starting any).
- ``between`` runs only when another iteration follows; ``every`` pauses after
  ``between``. Both apply to every loop mode.
- A ``cond`` with no true guard and no ``else`` finishes with ``fail``.
- ``bind`` stores the node's own value whatever its outcome -- the value
  before ``spec.ensures`` is applied (a failed ensures changes the outcome to
  ``fail`` and the value the parent sees to ``{reason, original}``; the bound
  variable keeps the node's own return shape).
- ``on`` handlers run as a child of the node; the handler's outcome replaces
  the node's. ``spec.ensures`` is checked on the node's own outcome first.
- par ``all`` fails fast with the failing branch's outcome/value; ``any`` with
  no ok branch and ``quorum:K`` that cannot be reached finish ``fail``.
  Branches still running when a par decides are cancelled (journaled).
- ``group``: members may be forked only while ``do`` runs; the group settles
  (by its ``settle`` mode over the members) once ``do`` finished ok and every
  member finished. A non-ok ``do`` cancels the members.
- Control signals (``continue``/``break``/``return``/``end``) leave every
  instance between the control and its target; a ``try`` with ``finally`` on
  the way runs the finally first and then resumes the signal.
- The run is ``done`` when the root finishes ``ok`` or with an outcome the
  chart's ``returns`` declares, ``failed`` otherwise.
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import json
import logging
import math
import os
import re
import secrets
import shutil
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from . import executors, ir
from . import store as store_mod
from .store import RunStore, StoreError

try:  # sibling modules; the runtime degrades without them
    from . import caps as caps_mod
except ImportError:  # pragma: no cover
    caps_mod = None  # type: ignore
from . import expr as expr_mod
from . import collections as col_mod
from . import question as q_mod
from . import resources as res_mod
from . import reply_schema as reply_schema_mod
from .inputs import RULES_HEADER
from claude_launcher import git_identity, posix_shell, request_context

log = logging.getLogger(__name__)

ST_RUNNING = "running"
ST_WAITING = "waiting_approval"
ST_DONE = "done"
ST_ABORTED = "aborted"
ST_FAILED = "failed"
LIVE_STATUSES = (ST_RUNNING, ST_WAITING)
FINISHED_STATUSES = (ST_DONE, ST_ABORTED, ST_FAILED)

AW_TASK = "task"
AW_CHOOSE = "choose"
AW_WAIT = "wait"
AW_DELEGATION = "delegation"
AW_PAUSE = "pause"
AW_LIMIT = "limit"
#: A task whose ``ask`` has not been answered yet: entering it needs an
#: approval (or, for an ask with ``options``, the decision is its result).
AW_APPROVAL = "approval"
#: A task whose ``ok`` report waits on its ``verify`` running in the background.
AW_VERIFY = "verifying"
#: A task that called a procedure (``flow_call``, doc 2.12): it is active
#: again, with the call's result, when the callee's nested run finishes.
AW_CALL = "calling"
#: An ``await`` node waiting on ``invoke async`` handles (docs 2.17.1).
AW_AWAIT = "awaiting"
#: A ``mutex`` block queued for its key in the machine's resource table
#: (docs 2.17.2): granted by a release elsewhere, seen at the next pass.
AW_RESOURCE = "resource"

#: Hold kinds (``state["approvals"]``). ``monitor_violation`` holds the whole
#: run; the others hold one instance.
HOLD_HALT = "monitor_violation"
HOLD_LOOP = "loop_limit"
HOLD_VISIT = "visit_limit"
#: An ``ok`` finish whose acceptance probes did not all pass.
HOLD_ACCEPTANCE = "acceptance"
#: How often a failed acceptance check is run again (flow_status, the clock).
ACCEPTANCE_RECHECK = 30.0
#: A verify that has not come back this long after its own timeout is
#: treated as lost (the process running it went away).
VERIFY_LOST_GRACE = 120.0

#: v1's default for a verify command (``cflow.model.DEFAULT_VERIFY_TIMEOUT``).
DEFAULT_VERIFY_TIMEOUT = 900.0
#: How much of a failed verify's output a refusal carries.
VERIFY_TAIL_LINES = 40
VERIFY_TAIL_CHARS = 4000

ASK_APPROVE = "approve"
ASK_DECLINE = "decline"
ASK_ABSTAIN = "abstain"
ASK_DECLINED = "declined"
#: A person's control on an ask that fell to them, not one of its options: put
#: the question back to its ``from`` groups instead of answering it. The case
#: it exists for is a candidate that could not answer -- a parent session that
#: exited while it held the question -- and comes back later, respawned
#: (claunch-m5frn).
ASK_RETRY = "retry"
#: A person's control on an ask that fell to them, beside ``retry``: hand the
#: question to the driving session's spawn parent (``driver_parent_of``),
#: whatever the parent's mesh role, instead of answering it (claunch-17ytf,
#: user decision (b) in th-2d00e5). The parent is asked once, for the ask's
#: own ``timeout``; its abstention or silence brings the question back to the
#: person. Nothing in the ask's ``from`` changes: the parent is not made an
#: automatic candidate.
ASK_TO_PARENT = "to-parent"
ASK_OTHERWISE_HUMAN = "human"
ASK_OTHERWISE_SELF = "self"
#: Where an open ask's resolution stands.
RES_ROUTING = "routing"   # a candidate group has to be resolved (asks.route)
RES_ASKED = "asked"       # with responder sessions, until ``deadline``
RES_HUMAN = "human"       # every group ran out; a person answers
RES_SELF = "self"         # every group ran out; the driver may decide
#: v1's patience with an unreadable roster (``cflow.engine.ROSTER_RETRY`` and
#: ``MAX_ROSTER_DEFERRALS``): a silent daemon defers routing instead of
#: spending the candidate groups.
ROSTER_RETRY = 30.0
MAX_ROSTER_DEFERRALS = 4

CALLER_AGENT = "agent"
CALLER_USER = "user"
#: The driving session's parent session, answering a person's gate on its
#: child's run (claunch-vjp4y). A person's gate -- a ``chooser: user`` choice,
#: the driver's move/report request, a forced report -- is normally answered
#: by a person; in a parent/child hierarchy the parent is the one who was
#: going to be asked anyway, and it answers inside its own turn instead of
#: waiting for somebody to look at the dashboard. The driver itself never
#: counts (a grant the asker can give itself is not a grant), and neither
#: does a sibling or any other session: the parent edge is read from the
#: session registry and copied into the run (``DRIVER_PARENT``).
CALLER_PARENT = "parent"

#: The ``from`` candidate role that names the driver's own parent session
#: (``{role: parent}``) instead of a mesh role (claunch-vjp4y.2). It is
#: resolved by :mod:`.asks` from ``DRIVER_PARENT``, never from the roster: the
#: parent relationship is not one the mesh knows.
PARENT_ROLE = "parent"

#: The ``from`` candidate that names the recorded owner of the run's own
#: worktree (``{owner: true}``, claunch-fnu6g E, D7). :mod:`.asks` resolves it
#: from ``daemon.tree_access.tree_of`` -- the tree record -- never from the
#: mesh roster; the value is :data:`..cflow.model.OWNER_ROLE` so both layers
#: spell it the same way.
OWNER_ROLE = "owner"

#: State key: the session that spawned the driver (``SessionDef.parent``),
#: recorded at start and refreshed by the daemon's v2 scan. Empty means the
#: run has no delegating parent -- the person answers every gate.
DRIVER_PARENT = "driver_parent"

#: State key of the driver's move request (:func:`request_move`): one per run,
#: pending until a person answers; a refusal stays until the driver files
#: another request or the run moves.
MOVE_REQUEST = "move_request"
#: ``filed_by`` of a move request the driver's parent filed on the child's
#: run (claunch-pubfq, flow_request_child_move). Only a person answers it --
#: never the parent that filed it -- and only that parent withdraws it.
FILED_BY_PARENT = "parent"

#: State key of the choices a person took for the driver (``select`` with
#: ``caller: user``), newest last, with the note they typed. The nudge that
#: tells the driver about a pick can be missed or compacted away; this is
#: where flow_status keeps it (claunch-e437w).
PERSON_PICKS = "person_picks"
PERSON_PICKS_KEPT = 5
#: State key counting a person's acts on the run (a pick for the driver, a
#: start input written by a person). A ``wait.backoff`` pause starts over
#: from its base when the count moved since the last pause (claunch-2ybw3.3).
PERSON_SEQ = "person_seq"
#: State key of each ``wait.backoff`` node's last pause, by node id:
#: ``{key, seconds, fired, person, instance, at}`` (claunch-2ybw3.3).
WAIT_BACKOFF = "wait_backoff"
#: How much of a person's note a nudge carries; the whole note is in
#: ``person_picks``.
NUDGE_NOTE_LIMIT = 1500
#: The two things a driver may ask a person for (``request_move``): a move
#: to a ``force_target`` node, or a report of one of its active tasks.
MOVE_KIND_MOVE = "move"
MOVE_KIND_REPORT = "report"

#: What a *gate ask* answers (claunch-vjp4y.2.1): a ``chooser: user`` choice,
#: or the driver's move/report request. A gate ask is an ordinary ask record
#: (``kind: "gate"`` in its ``gate`` field) opened when the gate stands, so
#: the candidate groups, deadline, ``_ask_escalate`` and ``delegate.allow``
#: rules the ask path already has are the ones the gate is answered by; its
#: answer applies as the pick or the move verdict rather than as a task's
#: outcome. It exists only while the gate has somewhere to route: with no
#: candidate that can answer, the gate is the person's alone, as before.
GATE_CHOICE = "choice"
GATE_MOVE = "move"
GATE_TARGETS = (GATE_CHOICE, GATE_MOVE)
#: The options a move/report gate is answered with (``resolve_move``).
MOVE_VERDICTS = ("approve", "deny")

#: Probe poll interval when a wait declares none.
DEFAULT_POLL = 60.0

ProbeRunner = Callable[[Any, str], Any]


class FlowError(Exception):
    """A refused operation; the message is written for the agent/user."""


# ---------------------------------------------------------------------------
# the run object


class Run:
    """One loaded run: chart + state + pending journal events."""

    def __init__(self, st: RunStore, chart: ir.Chart, state: Dict[str, Any],
                 now: Optional[float] = None) -> None:
        self.store = st
        self.chart = chart
        self.state = state
        self.now = time.time() if now is None else float(now)
        self.events: List[Dict[str, Any]] = []
        self.deferred_error: Optional[str] = None
        self._caps: Optional[Dict[str, Any]] = None
        #: Questions closed without an answer (timeout hop, cancellation,
        #: abstention): their responders are told after the lock is released.
        self.withdrawals: List[Dict[str, Any]] = []
        #: Responders whose deadline nears (``ask.remind_before``,
        #: claunch-yfgz4): reminded after the lock is released.
        self.reminders: List[Dict[str, Any]] = []
        #: Work that must happen after this run's lock is released (verify
        #: jobs, a nested run's result for its parent).
        self.after: List[Callable[[], Any]] = []
        #: Nested delegation runs to abort with this run's save.
        self.nested_aborts: List[Dict[str, Any]] = []
        #: Resource-table releases of the instances this transaction left
        #: (``(key, owner id, instance)``): written by :meth:`save` before the
        #: commit, so a refused operation releases nothing (docs 2.17.2).
        self.resource_releases: List[Tuple[str, str, str]] = []
        #: The chart this run's definition is being replaced with
        #: (:func:`update_definition`, claunch-f1og0). ``save`` hands it to
        #: the store's replacement door and clears it.
        self.new_chart: Optional[ir.Chart] = None

    # -- persistence -----------------------------------------------------
    @classmethod
    def load(cls, st: RunStore, now: Optional[float] = None) -> "Run":
        return cls(st, st.load_chart(), st.load_state(), now)

    def save(self) -> None:
        if any(ev.get("event") in PEER_VISIBLE for ev in self.events) and _has_peers(self):
            cwd, scope, now = str(self.store.cwd), self.store.scope, self.now
            self.after.append(lambda: poke_peers(cwd, scope, now))
        _apply_resource_releases(self)
        _sync_waiting(self)
        self.state["active"] = sorted(
            iid for iid, inst in self.state["inst"].items() if inst.get("await")
        )
        # "updated" moves only with a change: a pass of the clock that changes
        # nothing writes no new checkpoint revision.
        self.store.commit(self.state, self.events, touch="updated", chart=self.new_chart)
        self.new_chart = None
        self.events = []
        for link in self.nested_aborts:
            _abort_nested(link)
        self.nested_aborts = []
        if self.state.get("parent") and self.state.get("status") in FINISHED_STATUSES \
                and not self.state.get("delivered"):
            self.after.append(lambda: deliver_nested(str(self.store.cwd), self.store.scope))
        if self.withdrawals:
            pending, self.withdrawals = self.withdrawals, []
            sender = driver_of(self.state)
            self.after.append(lambda: _send_withdrawals(pending, sender))
        if self.reminders:
            due, self.reminders = self.reminders, []
            sender = driver_of(self.state)
            self.after.append(lambda: _send_reminders(due, sender))

    def run_after(self) -> None:
        """Run the work queued for after the lock (best effort)."""
        todo, self.after = self.after, []
        for fn in todo:
            try:
                fn()
            except Exception:  # noqa: BLE001 - recorded state is already safe
                pass

    def emit(self, event: str, **fields: Any) -> None:
        rec = {"ts": store_mod.utcnow(), "event": event}
        rec.update({k: v for k, v in fields.items() if v is not None})
        self.events.append(rec)

    # -- accessors -------------------------------------------------------
    @property
    def inst(self) -> Dict[str, Dict[str, Any]]:
        return self.state["inst"]

    @property
    def status(self) -> str:
        return self.state["status"]

    @property
    def caps(self) -> Dict[str, Any]:
        if self._caps is None:
            self._caps = _caps_from_json(self.state.get("caps"))
        return self._caps

    def node_of(self, iid: str) -> ir.Node:
        return self.chart.node(self.inst[iid]["node"])

    def alive(self, iid: Optional[str]) -> bool:
        return bool(iid) and iid in self.inst

    def children_of(self, iid: str) -> List[str]:
        return [k for k, v in self.inst.items() if v.get("parent") == iid]

    def new_id(self, prefix: str) -> str:
        self.state["seq"] = int(self.state.get("seq") or 0) + 1
        return f"{prefix}@{self.state['seq']}"

    def env(self, iid: Optional[str]) -> Dict[str, Any]:
        """The expression environment seen by an instance."""
        local = self.inst[iid]["env"] if iid and iid in self.inst else {}
        out: Dict[str, Any] = {}
        out.update(local.get("vars") or {})
        out.update({
            "params": local["params"] if "params" in local else self.state.get("params", {}),
            "data": self.state.get("data", {}),
            "prev": local.get("prev"),
            "item": local.get("item"),
            "result": _scoped_results(self, iid),
            "visits": self.state.get("visits", {}),
            "caps": {k: _cap_on(v) for k, v in self.caps.items()},
            "probe": self.state.get("probe", {}),
            # ``$session.parent`` (claunch-pubfq): a step that exists only
            # for a delegated run -- the parent's plan accept -- reads it in
            # a cond. "" (never null) when the driver has no parent, so
            # ``$session.parent != ''`` is false there.
            #
            # A parent on another host (claunch-oyrb6.2) fills ``parent``
            # with its session name too, so the parent's plan accept still
            # stands for that run; ``parent_host`` is its mesh machine id
            # ("" for a local parent). Authority does not follow the name:
            # gate_authority reads the local parent only.
            "session": _session_env(self.state),
        })
        if _col_specs(self):
            # ``${col.<name>}`` (prompts)
            out["col"] = _LazyCols(self.state.get("collections") or {})
        # items()/count()/fresh()/exists() and side() (doc 2.7, 2.9)
        out[expr_mod.COLLECTIONS_KEY] = _ColResolver(self)
        qtypes = (self.chart.meta or {}).get("question_types")
        if qtypes:
            out[expr_mod.QUESTIONS_KEY] = qtypes  # guide(name), docs 2.10
        return out


class _LazyCols(dict):
    """``${col.<name>}``: each collection's records, copied when a template
    reads that name (claunch-1jy63.2).

    The environment is built for every expression a pass evaluates, and
    copying every collection's records each time was a third of the clock's
    CPU (1,194 builds, 2.1M deepcopy calls in one pass) for a name only
    prompts read. A name is copied on first read and kept for the life of
    this environment, so a read sees the records as they were then, as the
    eager copy did."""

    def __init__(self, cols: Dict[str, Any]) -> None:
        super().__init__()
        self._cols = cols

    def _fill(self, key: Any) -> None:
        if key in self._cols and not dict.__contains__(self, key):
            dict.__setitem__(self, key, col_mod.items(self._cols[key]))

    def _fill_all(self) -> None:
        for key in self._cols:
            self._fill(key)

    def __getitem__(self, key: Any) -> Any:
        self._fill(key)
        return dict.__getitem__(self, key)

    def get(self, key: Any, default: Any = None) -> Any:
        self._fill(key)
        return dict.get(self, key, default)

    def __contains__(self, key: object) -> bool:
        return key in self._cols

    def __iter__(self):
        return iter(self._cols)

    def __len__(self) -> int:
        return len(self._cols)

    def keys(self):
        self._fill_all()
        return dict.keys(self)

    def values(self):
        self._fill_all()
        return dict.values(self)

    def items(self):
        self._fill_all()
        return dict.items(self)

    def __eq__(self, other: object) -> bool:
        self._fill_all()
        return dict.__eq__(self, other)

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        self._fill_all()
        return dict.__repr__(self)


def _sync_waiting(r: "Run") -> None:
    """``status``/``reason`` from the open approvals: the run is
    ``waiting_approval`` while something only a person can release holds it
    (a loop or visit limit, a halting monitor, an ask that fell to
    ``human``). Every path that adds or removes a hold -- including every
    cancellation -- goes through here on save, so status and reason never
    outlive the hold that set them. A halt names the reason whenever present."""
    if r.state.get("status") not in LIVE_STATUSES:
        return
    holds = [a for a in r.state.get("approvals") or []
             if a.get("kind") != "ask" or a.get("resolution") == RES_HUMAN]
    if holds:
        kinds = [a.get("kind") for a in holds]
        r.state["status"] = ST_WAITING
        if HOLD_HALT in kinds:
            r.state["reason"] = HOLD_HALT
        elif r.state.get("reason") not in kinds:
            r.state["reason"] = kinds[0]
    else:
        r.state["status"] = ST_RUNNING
        r.state["reason"] = None


def _halted(r: "Run") -> List[str]:
    """Names of the halting monitors that hold the run (empty: not halted)."""
    return [str(a.get("monitor")) for a in r.state.get("approvals") or []
            if a.get("kind") == HOLD_HALT]


def driver_of(state: Dict[str, Any]) -> str:
    """The session that drives a run (recorded at start; older runs: the
    scope when it names a session)."""
    if "driver" in state:
        return str(state.get("driver") or "")
    scope = str(state.get("scope") or "")
    return "" if scope in ("", store_mod.DEFAULT_SCOPE) else store_mod.session_of(scope)


#: Run-state key recording time-driven moves its driver has not been shown
#: (claunch-2ybw3.15): ``{"count": n, "at": epoch}``. Written when a call that
#: is not the driver's own -- a CLI ``cflow2 status`` from another session, a
#: parent's ``flow_select`` on a child's scope, the daemon's ``asks.tick`` or web
#: API -- applies a due timeout, hold or wait; read and cleared by the clock's
#: next pass (:func:`take_unseen_moves`), which tells the driver. Without it the
#: clock's own ``wait_tick`` found nothing left to move (``ticked`` 0) and the
#: driver was never told (s7073-t, 2026-11-23 19:45:23Z).
UNSEEN_MOVES = "unseen_moves"

#: The session making the current call, when it says so (:func:`acting_as`):
#: the MCP server and the CLI set it from ``CLAUNCH_SESSION``. The daemon
#: never sets it, so every call made inside the daemon reads as "not the
#: driver" -- the daemon's own environment may carry a ``CLAUNCH_SESSION``
#: (a restart started by a session's workflow) and is deliberately not read.
_ACTOR: "contextvars.ContextVar[str]" = contextvars.ContextVar("cflow2_actor", default="")


@contextlib.contextmanager
def acting_as(session: Optional[str]) -> Any:
    """Calls inside this block are made by ``session`` (the driver when it is
    the run's ``driver``; see :data:`UNSEEN_MOVES`)."""
    token = _ACTOR.set(str(session or "").strip())
    try:
        yield
    finally:
        _ACTOR.reset(token)


def _by_driver(r: "Run") -> bool:
    actor = _ACTOR.get()
    return bool(actor) and actor == driver_of(r.state)


def _note_time_moves(r: "Run", moved: int) -> None:
    """Record (or clear) :data:`UNSEEN_MOVES` after a call applied time moves.

    The driver's own call shows it the run, so it clears what was owed; a
    finished run owes nothing. Any other caller's moves are added up."""
    if r.status not in LIVE_STATUSES or _by_driver(r):
        r.state.pop(UNSEEN_MOVES, None)
        return
    if moved:
        prev = r.state.get(UNSEEN_MOVES) or {}
        r.state[UNSEEN_MOVES] = {"count": int(prev.get("count") or 0) + int(moved),
                                 "at": r.now}


def take_unseen_moves(*, cwd: Optional[str] = None, scope: Optional[str] = None,
                      now: Optional[float] = None) -> int:
    """Read and clear :data:`UNSEEN_MOVES` (the clock, once per slot per
    pass): how many time-driven moves the driver has not been shown. A run
    that is no longer live has its record dropped and owes nothing."""
    st = RunStore(cwd, scope)
    try:
        if UNSEEN_MOVES not in st.load_state():
            return 0
    except StoreError:
        return 0
    with st.lock():
        r = Run.load(st, now)
        rec = r.state.pop(UNSEEN_MOVES, None)
        if rec is None:
            return 0
        r.save()
    return int((rec or {}).get("count") or 0) if r.status in LIVE_STATUSES else 0


def driver_parent_of(state: Dict[str, Any]) -> str:
    """The session that spawned the run's driver (``DRIVER_PARENT``), or "".

    Written at start (``flow_start`` asks the daemon) and refreshed by the
    daemon's v2 scan, so a reparent moves the delegation with it. An empty
    value means nobody is delegated: the run's gates are a person's alone.
    """
    return str(state.get(DRIVER_PARENT) or "").strip()


def driver_parent_ref(state: Dict[str, Any]):
    """The run's driver parent, local or on another host
    (:class:`claude_launcher.parent_ref.ParentRef`), or ``None``.

    Beside :func:`driver_parent_of`, whose meaning (the LOCAL parent's name)
    does not change: a remote parent is read from ``DRIVER_PARENT_REMOTE``,
    kept in step with the driver's record by the daemon's v2 scan
    (cflow_clock._sync_driver_parent). Use this where "no parent" and "a
    parent elsewhere" must be told apart -- a remote parent is never a local
    session, whatever its name.
    """
    from .. import parent_ref

    return parent_ref.of_state(state, driver_parent_of(state))


def _session_env(state: Dict[str, Any]) -> Dict[str, str]:
    ref = driver_parent_ref(state)
    return {"driver": driver_of(state),
            "parent": ref.session if ref else "",
            "parent_host": (ref.machine or "") if ref else ""}


def gate_authority(state: Dict[str, Any], session: str) -> str:
    """Who may answer this run's person gates: ``CALLER_USER`` when the
    caller is a terminal outside the run's session, ``CALLER_PARENT`` when it
    is the driver's parent session, "" when it is nobody.

    The driver is never included, whoever asks: an agent answering its own
    gate defeats the reason the gate exists. A gate an agent cannot take
    stays a person's, so a run with no parent loses nothing.
    """
    session = str(session or "").strip()
    if not session:
        return CALLER_USER
    if session == driver_of(state).strip():
        return ""
    parent = driver_parent_of(state)
    return CALLER_PARENT if parent and session == parent else ""


def parent_asked(state: Dict[str, Any]) -> List[str]:
    """The ids of open asks a routed group is holding for the driver's
    parent (claunch-rbn72).

    A person's gate that was routed (``ask.from`` naming ``{role: parent}``)
    stands at ``resolution: asked`` while the parent has it, and the run is
    not ``waiting_approval`` at that point -- so the dashboard's ``owed``
    readers saw nothing at all. The delegation adds a hand and takes none
    away: the person may answer first, and this is what says so. Empty for a
    run with no parent, an ask with no deadline-free parent in its ``asked``
    list, or one that already fell through to ``human`` (which those readers
    list on their own)."""
    parent = driver_parent_of(state)
    if not parent:
        return []
    out: List[str] = []
    for rec in (state.get("asks") or {}).values():
        if rec.get("status") != "open" or rec.get("resolution") != RES_ASKED:
            continue
        if any(str(e.get("session") or "") == parent for e in rec.get("asked") or []):
            out.append(str(rec.get("id") or ""))
    return [x for x in out if x]


def _cap_on(value: Any) -> bool:
    if isinstance(value, dict):
        return bool(value.get("enabled"))
    if hasattr(value, "enabled"):
        return bool(value.enabled)
    return bool(value)


def _caps_to_json(caps: Any) -> Optional[Dict[str, Any]]:
    if caps is None:
        return None
    out: Dict[str, Any] = {}
    for key, value in dict(caps).items():
        if hasattr(value, "to_dict"):
            out[key] = value.to_dict()
        elif isinstance(value, dict):
            out[key] = dict(value)
        else:
            out[key] = {"enabled": bool(value), "args": [], "source": "given"}
    return out


def _caps_from_json(raw: Any) -> Dict[str, Any]:
    if not raw:
        return {}
    out: Dict[str, Any] = {}
    for key, value in raw.items():
        if caps_mod is not None and isinstance(value, dict):
            out[key] = caps_mod.Capability(
                enabled=bool(value.get("enabled")), args=list(value.get("args") or []),
                source=str(value.get("source") or caps_mod.SOURCE_DEFAULT),
            )
        else:
            out[key] = _cap_on(value)
    return out


def node_key(node: ir.Node) -> str:
    """The name a node's result and visits are kept under."""
    return node.label or node.id


def _result_scopes(r: "Run", iid: Optional[str]) -> List[str]:
    """``iid`` and its ancestors, innermost first, that run beside siblings of
    the same chart: a group member, a parallel foreach item, a par branch.

    Their nodes share labels (:func:`node_key`), so the run-wide ``result``
    table holds whichever sibling reported last; each of these instances also
    keeps the results of the nodes finished under it (claunch-vmv24)."""
    out: List[str] = []
    cur = iid
    while cur and cur in r.inst:
        role = str(r.inst[cur].get("role") or "")
        if role == "member" or role.startswith(("item:", "branch:")):
            out.append(cur)
        cur = r.inst[cur].get("parent")
    return out


def _scoped_results(r: "Run", iid: Optional[str]) -> Dict[str, Any]:
    """``$result`` as ``iid`` sees it: the run-wide table, with each enclosing
    sibling instance's own results over it (the innermost last)."""
    table = r.state.get("result", {})
    scopes = _result_scopes(r, iid)
    if not scopes:
        return table
    out = dict(table)
    for sid in reversed(scopes):
        out.update(r.inst[sid].get("results") or {})
    return out


def shown_label(chart: ir.Chart, node: ir.Node) -> Optional[str]:
    """The label a reader is shown for ``node`` (status, briefs, asks).

    A node inlined from a ``call`` keeps its own name as its label -- the
    procedure reads its results under it (:func:`node_key`) -- so a chart
    that calls one procedure from several sites has several nodes under one
    label, and every one of them read the same: improv-worker-v2's ask-user
    sites all showed ``ask-pose`` (claunch-tm5ki). Such a label is shown
    with the author ids on its path in front
    (``round/resolve/issue-decision/ask-pose``): each segment of the node's
    id stands for the authored node it was generated under
    (``issue-decision.call`` for ``issue-decision``), and a segment with no
    authored node (``body.0``) adds nothing. A label no other node shares is
    shown as it is. :func:`_find` accepts a shown label as a reference.
    """
    if not node.label:
        return None
    if sum(1 for label in chart.labels() if label == node.label) < 2:
        return node.label
    segs = node.id.split("/")[:-1]
    names = [_authored(chart, "/".join(segs[:i]), seg) for i, seg in enumerate(segs)]
    return "/".join([n for n in names if n] + [node.label])


def _authored(chart: ir.Chart, prefix: str, seg: str) -> Optional[str]:
    """The author id an id segment stands for: the segment's own node when
    it has one, else the node its generated suffixes were added to
    (``issue-decision.call`` -> ``issue-decision``); None for a path with no
    authored node (``body.0``)."""
    head = seg
    while True:
        cand = chart.nodes.get(f"{prefix}/{head}" if prefix else head)
        if cand is not None and cand.label:
            return cand.label
        if "." not in head:
            return None
        head = head.rsplit(".", 1)[0]


# ---------------------------------------------------------------------------
# expressions, values, rendering


def _eval(r: Run, iid: Optional[str], text: Any) -> Any:
    return expr_mod.evaluate(text, r.env(iid))


def _guard(r: Run, iid: Optional[str], text: Optional[str]) -> bool:
    if text is None:
        return True
    return expr_mod.truthy(_eval(r, iid, text))


def _values(r: Run, iid: Optional[str], spec: Any) -> Dict[str, Any]:
    """Evaluate a ``with_``/return ``value`` map (``{k: {expr}|{lit}}``)."""
    out: Dict[str, Any] = {}
    for key, item in (spec or {}).items():
        if isinstance(item, dict) and "expr" in item:
            out[key] = _eval(r, iid, item["expr"])
        elif isinstance(item, dict) and "lit" in item:
            out[key] = item["lit"]
        else:
            out[key] = item
    return out


def eval_values(r: Run, iid: Optional[str], spec: Any) -> Dict[str, Any]:
    """:func:`_values` for the daemon: a ``session`` task's ``session_inputs``
    evaluated in the delegated task's scope when its child is spawned
    (claunch-yunqs)."""
    return _values(r, iid, spec)


_REF = re.compile(r"\$\{([^}]*)\}")
_CALL_START = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\s*\(")


def render(text: Optional[str], env: Dict[str, Any]) -> str:
    """Substitute ``${...}`` value references. ``${frag:...}`` (already
    expanded by the compiler) and references that evaluate to null or fail
    are left as written, so the reader sees what is unresolved."""
    if not text:
        return text or ""

    def repl(m: "re.Match[str]") -> str:
        inner = m.group(1).strip()
        if not inner or inner.startswith("frag:"):
            return m.group(0)
        # ``${guide($params.format)}``: a function call keeps its spelling
        src = inner if inner.startswith("$") or _CALL_START.match(inner) else "$" + inner
        try:
            value = expr_mod.evaluate(src, env)
            if value is None:
                return m.group(0)
            if isinstance(value, str):
                return value
            return json.dumps(value, ensure_ascii=False)
        except (expr_mod.ExprError, TypeError, ValueError, RecursionError, OverflowError):
            return m.group(0)

    return _REF.sub(repl, text)


# -- return schemas ----------------------------------------------------------

_TYPES = {
    "str": lambda v: isinstance(v, str),
    "int": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "float": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "bool": lambda v: isinstance(v, bool),
    "list": lambda v: isinstance(v, list),
    "dict": lambda v: isinstance(v, dict),
    "any": lambda v: True,
    # a string here; a report also resolves it in the run's checkout
    # (:func:`resolve_commits`)
    "commit": lambda v: isinstance(v, str),
}

#: The ``returns`` type of a commit a task reports (a landing's ``tip``): the
#: report is refused unless the value names exactly one commit in the run's
#: checkout, and the full 40-character hash is what gets recorded
#: (claunch-ega6b). An abbreviated ``929c185370`` went into ``data.landing``
#: as typed, and every landed-check against it was undecidable.
COMMIT_TYPE = "commit"
#: What a reported commit may be spelled as: a hash, abbreviated or not. A
#: ref name (``HEAD``, a branch) would resolve to whatever it points at when
#: the report lands, which is not a record of what was pushed.
_COMMIT_SPELLING = re.compile(r"^[0-9a-fA-F]{4,64}$")
_COMMIT_RESOLVE_TIMEOUT = 15.0


def _commit_checkout(r: "Run") -> str:
    """Where a reported commit is looked up: the round's chosen worktree when
    the run works in another checkout (``data.workspace_move``), else the
    run's own directory."""
    move = (r.state.get("data") or {}).get("workspace_move")
    tree = move.get("worktree") if isinstance(move, dict) else None
    return str(tree) if tree else str(r.store.cwd)


def _git_answer(cwd: str, *args: str) -> Tuple[Optional[int], str, str]:
    try:
        proc = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True,
                              timeout=_COMMIT_RESOLVE_TIMEOUT, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, "", str(exc)
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


def resolve_commits(schema: Dict[str, Any], outcome: str, value: Any, cwd: str) -> Any:
    """``value`` with each field ``schema`` types ``commit`` replaced by the
    full hash it names in the checkout at ``cwd``; raises :class:`FlowError`
    naming the field when a value is not a hash, names no commit there, or
    names more than one.

    A directory that is not a git checkout cannot tell, so the value passes
    as reported -- a run is only ever started outside one by a test."""
    fields = (schema or {}).get(outcome)
    if not isinstance(fields, dict) or not isinstance(value, dict):
        return value
    names = [f for f, t in fields.items()
             if isinstance(t, str) and t.rstrip("?") == COMMIT_TYPE
             and isinstance(value.get(f), str)]
    if not names:
        return value
    code, _out, _err = _git_answer(cwd, "rev-parse", "--git-dir")
    if code != 0:
        return value
    out = dict(value)
    for name in names:
        given = out[name].strip()
        if not _COMMIT_SPELLING.match(given):
            raise FlowError(f"field {name!r} must be a commit hash, got {out[name]!r}")
        # No --quiet: it suppresses git's "short object ID ... is ambiguous"
        # on stderr, which is how an ambiguous abbreviation is told apart from
        # one that names no commit.
        code, full, err = _git_answer(cwd, "rev-parse", "--verify",
                                      f"{given}^{{commit}}")
        if code != 0 or not re.match(r"^[0-9a-f]{40,64}$", full):
            why = "ambiguous" if "ambiguous" in err else f"not a commit in {cwd}"
            raise FlowError(f"field {name!r}: {given!r} is {why} -- report the full hash "
                            f"(git rev-parse <branch>)")
        out[name] = full
    return out


def fill_optional(returns: Dict[str, Any], outcome: str, value: Any) -> Any:
    """A ``return``'s value with the declared optional fields (``str?``…) it
    left out set to null (docs 2.2, returns): a record need not spell out
    ``field: null`` for each one. Other values pass through."""
    fields = (returns or {}).get(outcome)
    if not isinstance(fields, dict) or not (value is None or isinstance(value, dict)):
        return value
    missing = [f for f, t in fields.items()
               if isinstance(t, str) and t.endswith("?") and f not in (value or {})]
    if not missing:
        return value
    out = dict(value or {})
    for f in missing:
        out[f] = None
    return out


def returns_of(node: ir.Node) -> Dict[str, Dict[str, str]]:
    """The schema a node's result is validated against (``{ok: {}}`` default)."""
    schema = node.get("returns")
    if isinstance(schema, dict) and schema:
        return schema
    return {ir.OUTCOME_OK: {}}


def validate_result(schema: Dict[str, Any], outcome: str, value: Any, *,
                    qtypes: Optional[Dict[str, Any]] = None,
                    params: Optional[Dict[str, Any]] = None) -> List[str]:
    """Problems with ``(outcome, value)`` against ``schema``; empty when fine.

    ``fail`` is always accepted (the engine's own failure outcome); a declared
    ``fail`` still has its fields checked. Fields are required unless the type
    ends in ``?``; extra fields are allowed. A ``question:<type>`` field
    (docs 2.10) is checked against that question type from ``qtypes``;
    ``question:$params.<p>`` names the type through ``params``. Without
    ``qtypes`` such a field only has to be an object.
    """
    if not isinstance(outcome, str) or not outcome:
        return ["outcome must be a non-empty string"]
    if outcome not in schema:
        if outcome == ir.OUTCOME_FAIL:
            return []
        return [f"unknown outcome {outcome!r} (declared: {', '.join(schema) or 'ok'}, or fail)"]
    fields = schema.get(outcome) or {}
    if not fields:
        return []
    if value is None:
        value = {}
    if not isinstance(value, dict):
        return [f"value for outcome {outcome!r} must be an object with "
                f"{', '.join(fields)}; got {type(value).__name__}"]
    errors: List[str] = []
    for name, ftype in fields.items():
        ftype = str(ftype)
        optional = ftype.endswith("?")
        base = ftype[:-1] if optional else ftype
        if name not in value or value[name] is None:
            if not optional:
                errors.append(f"missing field {name!r} ({ftype})")
            continue
        qname = q_mod.return_type(ftype)
        if qname is not None:
            errors.extend(_question_field(name, qname, value[name], qtypes, params))
            continue
        if base in reply_schema_mod.RETURN_TYPE_SCHEMA:
            # one definition for engine validation and the v3 response schema
            # (claunch-kj99i.1 invariant 4): reply_schema.type_schema(ftype)
            if not reply_schema_mod.field_accepts(ftype, value[name]):
                errors.append(
                    f"field {name!r} must be {base}, got {type(value[name]).__name__}"
                )
            continue
        check = _TYPES.get(base)
        if check is not None and not check(value[name]):
            errors.append(
                f"field {name!r} must be {base}, got {type(value[name]).__name__}"
            )
    return errors


def question_type(qname: str, qtypes: Optional[Dict[str, Any]],
                  params: Optional[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], str]:
    """``(declaration, name)`` for a question type named literally or as
    ``$params.<p>``; the declaration is None when it cannot be found."""
    if qname.startswith("$params."):
        qname = str((params or {}).get(qname[len("$params."):]) or "")
    return (qtypes or {}).get(qname), qname


def _question_field(name: str, qname: str, v: Any, qtypes: Optional[Dict[str, Any]],
                    params: Optional[Dict[str, Any]]) -> List[str]:
    if not isinstance(v, dict):
        return [f"field {name!r} must be an object (question {qname}), got {type(v).__name__}"]
    if qtypes is None:
        return []
    decl, resolved = question_type(qname, qtypes, params)
    if decl is None:
        return [f"field {name!r}: no question type {resolved or qname!r}"]
    _norm, errs = q_mod.validate(v, decl)
    return [f"field {name!r} ({resolved}): {e}" for e in errs]


# ---------------------------------------------------------------------------
# entering nodes


def _splice_env(r: Run, parent: Optional[str], splice: Dict[str, Any],
                base: Dict[str, Any]) -> Dict[str, Any]:
    """A spliced block sees the environment of the call it was written at
    (``$params``, a foreach item, waterfall ``$prev``), not the procedure's:
    the env the call's scope instance saved before binding its params. A
    block written in the workflow body sees the run's params."""
    call = splice.get("call")
    cur = parent
    while cur is not None and cur in r.inst:
        if r.inst[cur]["node"] == call:
            saved = r.inst[cur]["frame"].get("caller_env")
            return dict(saved) if saved is not None else base
        cur = r.inst[cur].get("parent")
    return base


def _enter(r: Run, node_id: str, parent: Optional[str], role: str,
           env: Optional[Dict[str, Any]] = None) -> str:
    node = r.chart.node(node_id)
    iid = _new_instance(r, node, parent, role, env)
    key = node_key(node)
    limit = _max_visits(r, key)
    if limit is not None and _visits_counted(r, iid, key) > limit:
        _visit_limit(r, iid, node)
        return iid
    _enter_body(r, iid, node)
    return iid


def _new_instance(r: Run, node: ir.Node, parent: Optional[str], role: str,
                  env: Optional[Dict[str, Any]] = None) -> str:
    """The instance record of an entered node, its visit counted and its
    ``entered`` journaled -- everything of :func:`_enter` but the body."""
    node_id = node.id
    iid = r.new_id(node_id)
    base = dict(r.inst[parent]["env"]) if parent and parent in r.inst else {}
    if (node.get("splice") or {}).get("call"):
        # the procedure's own bindings (its foreach item, waterfall prev) are
        # not the block's: only the call site's environment
        base = _splice_env(r, parent, node.get("splice") or {}, base)
    elif env:
        base.update(env)
    r.inst[iid] = {
        "id": iid, "node": node_id, "parent": parent, "role": role,
        "env": base, "frame": {}, "await": None,
        # The definition text this instance entered under: a later
        # definition update must not rewrite the prompt of a task already
        # under way (claunch-f1og0, :func:`_prompt_src`).
        "prompt_src": _prompt_src(node, r.chart),
        "entered": store_mod.utcnow(), "entered_at": r.now,
    }
    key = node_key(node)
    visits = r.state.setdefault("visits", {})
    visits[key] = int(visits.get(key) or 0) + 1
    _count_iteration_visit(r, iid, key)
    r.emit("entered", node=node_id, instance=iid, type=node.type, label=node.label or None)
    return iid


def _enter_body(r: Run, iid: str, node: ir.Node) -> None:
    # claunch-fnu6g D: a node that writes the tree needs its owner here, and
    # its HEAD/branch/index are captured for the exit comparison.
    err = _tree_guard_enter(r, iid, node)
    if err:
        _complete(r, iid, ir.OUTCOME_FAIL, {"reason": err})
        return
    # doc 4.5: do (at enter) -> triggers (at enter) -> the body
    err = _apply_effects(r, iid, node, AT_ENTER)
    if err:
        _complete(r, iid, ir.OUTCOME_FAIL, {"reason": err})
        return
    _queue_triggers(r, iid, node, AT_ENTER)
    if node.type == ir.T_SCOPE and not _scope_params(r, iid, node):
        return
    if ir.delegated(node.executor) and _delegate(r, iid):
        return
    _ENTER[node.type](r, iid, node)


# -- the tree-write guard (claunch-fnu6g D) ------------------------------------


def _tree_guard_enter(r: "Run", iid: str, node: ir.Node) -> Optional[str]:
    """The refusal text when a tree-write node may not start here, else None;
    captures the tree facts the exit comparison reads."""
    from . import tree_guard

    if not tree_guard.watches(node):
        return None
    found = tree_guard.entry_check(node, driver_of(r.state), str(r.store.cwd))
    if found:
        refusal = found["message"]
        # The kind, tree and owner ride on the record so the daemon can file
        # a request a person approves for an ownership refusal (claunch-bxqxw).
        _record_tree_violation(r, iid, node, "entry", refusal,
                               detail={"reason": found.get("reason") or "",
                                       "tree": found.get("tree") or "",
                                       "owner": found.get("owner") or "",
                                       "driver": driver_of(r.state) or ""})
        r.emit("tree_violation", kind="entry", node=node.id, instance=iid,
               message=refusal, reason=found.get("reason") or "")
        return refusal
    snap = tree_guard.snapshot(str(r.store.cwd))
    if snap:
        r.inst[iid].setdefault("frame", {})["tree_guard"] = snap
    return None


def _tree_guard_exit(r: "Run", iid: str, node: ir.Node) -> Optional[str]:
    """The violation text when the node changed what its effects do not
    permit, else None. A node entered before this check existed has no
    snapshot and is not compared."""
    from . import tree_guard

    before = (r.inst.get(iid) or {}).get("frame", {}).get("tree_guard")
    if not before:
        return None
    effects = tree_guard.effects_of(node)
    after = tree_guard.snapshot(str(r.store.cwd))
    changes = tree_guard.compare(before, after, effects)
    if not changes:
        return None
    # A change the daemon itself made (a forced merge or a discard from the
    # quick-fork merge press) is recorded in the tree record with the same
    # from/to snapshots. An exact, unconsumed match is reported as the
    # daemon's write -- not as this node's violation -- and is consumed, so
    # it cannot excuse a later transition (claunch-fnu6g.6).
    from ..daemon import tree_access
    excused = tree_access.consume_daemon_write(str(r.store.cwd), before, after)
    if excused is not None:
        r.emit("tree_daemon_change", node=node.id, instance=iid,
               what=excused.get("what"), session=excused.get("session"),
               changes=changes)
        return None
    message = tree_guard.violation_text(node, effects, changes)
    _record_tree_violation(r, iid, node, "exit", message, changes)
    r.emit("tree_violation", kind="exit", node=node.id, instance=iid,
           changes=changes, message=message)
    return message


def _record_tree_violation(r: "Run", iid: str, node: ir.Node, kind: str,
                           message: str, changes: Optional[List[str]] = None,
                           detail: Optional[Dict[str, str]] = None) -> None:
    """One record per violation, kept in the run state: the dashboard card
    (``daemon/cflow2_clock.py``) reads the ones it has not shown yet."""
    rec: Dict[str, Any] = {
        "kind": kind, "node": node.id, "instance": iid,
        "label": node.label or node.id, "at": store_mod.utcnow(),
        "effects": [str(e) for e in (node.get("effects") or [])],
        "message": message,
    }
    if changes:
        rec["changes"] = list(changes)
    if detail:
        rec.update({k: v for k, v in detail.items() if v})
    r.state.setdefault("tree_violations", []).append(rec)


# -- the run-wide visit limit (chart meta ``max_visits``) ----------------------


def _max_visits(r: Run, key: str) -> Optional[int]:
    """The visits ``key`` may have; ``None`` when the chart sets
    ``max_visits: 0`` (no limit, doc 2.1)."""
    base = (r.chart.meta or {}).get("max_visits")
    try:
        base = ir.DEFAULT_MAX_VISITS if base is None else int(base)
    except (TypeError, ValueError):
        base = ir.DEFAULT_MAX_VISITS
    if base == 0:
        return None
    return base + int((r.state.get("visit_extra") or {}).get(key) or 0)


#: frame key of a loop instance: the visits counted in its current iteration
#: (claunch-1ltj1), ``{"at": <iteration tag>, "counts": {node key: n}}``; a
#: parallel foreach keeps one such record per item under ``"items"``.
ITER_VISITS = "iter_visits"


def _iteration_of(r: Run, iid: str) -> Optional[Tuple[str, str]]:
    """The nearest loop instance ``iid`` runs inside and the tag of the
    iteration it runs in, or ``None`` outside every loop.

    ``iid`` is inside a loop when its parent chain reaches the loop through
    the loop's ``body`` or ``between`` child (one iteration and the step after
    it), or through an item of a parallel foreach. The tag is the loop's
    ``iter`` for the first two, ``item:<i>`` for the third: parallel items run
    side by side and each is its own iteration."""
    child = iid
    cur = (r.inst.get(iid) or {}).get("parent")
    while cur and cur in r.inst:
        rec = r.inst[cur]
        role = str((r.inst.get(child) or {}).get("role") or "")
        if r.chart.node(rec["node"]).type == ir.T_LOOP:
            if role.startswith("item:"):
                return cur, role
            if role in ("body", "between"):
                return cur, f"iter:{int(rec['frame'].get('iter') or 0)}"
        child, cur = cur, rec.get("parent")
    return None


def _count_iteration_visit(r: Run, iid: str, key: str) -> None:
    """Count the entry of ``iid`` (node key ``key``) against the iteration it
    runs in, and keep on the instance the count its visit limit compares
    (``visit_n``).

    claunch-1ltj1 (the user's rule): a loop bounds its own iterations with
    ``max``, so a node in its body is entered once per iteration as often as
    ``max`` allows -- the run-wide ``max_visits`` must not stop it first
    (the scheduler's ``schedule.do`` stopped at entry 201 while its loop
    allowed 5000). The limit still guards a cycle inside one iteration (a
    transition back, a retry path, a forced move into the body): a node under
    a loop is compared with the entries counted since the nearest loop's
    current iteration started. Outside every loop the count is the run's
    (``visits``), as before. ``visits`` -- what ``$visits`` reads and the
    dashboard shows -- keeps counting across iterations."""
    inst = r.inst[iid]
    where = _iteration_of(r, iid)
    if where is None:
        inst["visit_n"] = int(r.state["visits"].get(key) or 0)
        return
    loop, tag = where
    frame = r.inst[loop]["frame"]
    if tag.startswith("item:"):
        rec = frame.setdefault(ITER_VISITS, {}).setdefault("items", {}).setdefault(
            tag, {"at": tag, "counts": {}})
    else:
        rec = frame.get(ITER_VISITS) or {}
        if rec.get("at") != tag:
            rec = {"at": tag, "counts": {}}
            frame[ITER_VISITS] = rec
    counts = rec.setdefault("counts", {})
    counts[key] = int(counts.get(key) or 0) + 1
    inst["visit_n"] = counts[key]
    inst["visit_loop"] = loop


def _visits_counted(r: Run, iid: str, key: str) -> int:
    """The count the visit limit of instance ``iid`` compares: its entries in
    the iteration it runs in, or the run's entries outside every loop. An
    instance entered before this count existed has none: the run's count."""
    n = (r.inst.get(iid) or {}).get("visit_n")
    if n is None:
        return int((r.state.get("visits") or {}).get(key) or 0)
    return int(n)


def _visit_scope_view(r: Run, iid: str, key: str) -> Dict[str, Any]:
    """What a visit-limit entry says of the count it compared: for a node
    under a loop, the loop it was counted in (``per: "iteration"``,
    ``loop``) and the run's count (``visits_total``) beside it."""
    loop = (r.inst.get(iid) or {}).get("visit_loop")
    if not loop or loop not in r.inst:
        return {}
    lnode = r.chart.node(r.inst[loop]["node"])
    return {"per": "iteration", "loop": shown_label(r.chart, lnode) or lnode.id,
            "visits_total": int((r.state.get("visits") or {}).get(key) or 0)}


def _limit_hold_of_node(node: ir.Node) -> Optional[Dict[str, Any]]:
    """A loop's ``limit_hold`` (claunch-1ltj1). ``visit_hold`` (claunch-fb1ej)
    is its former name: a chart compiled before the rename -- a running run's
    snapshot -- carries only that key."""
    return node.get("limit_hold") or node.get("visit_hold") or None


def _visit_hold_of(r: Run, iid: str) -> Optional[Dict[str, Any]]:
    """The hold policy (``limit_hold``, formerly ``visit_hold``) that answers
    a visit limit parked on instance ``iid``: the one its parent loop declares
    when ``iid`` is that loop's body, else ``None`` (the plain hold)."""
    inst = r.inst.get(iid) or {}
    parent = inst.get("parent")
    if not parent or parent not in r.inst or inst.get("role") != "body":
        return None
    pnode = r.chart.node(r.inst[parent]["node"])
    if pnode.type != ir.T_LOOP:
        return None
    return _limit_hold_of_node(pnode)


def _visit_hold_view(hold: Dict[str, Any], opened_at: Optional[float]) -> Dict[str, Any]:
    """What a visit-limit entry carries of its loop's ``visit_hold``: the
    raises, the input a release turns off, and when the timeout releases."""
    out: Dict[str, Any] = {"extend": list(hold.get("extend") or []),
                           "release": hold.get("release"),
                           "timeout": hold.get("timeout")}
    if hold.get("timeout") and isinstance(opened_at, (int, float)):
        out["deadline"] = float(opened_at) + float(hold["timeout"])
    return out


def _visit_limit(r: Run, iid: str, node: ir.Node) -> None:
    """Entering ``node`` once more would pass the run's ``max_visits``: the
    instance is parked before its body starts and the run holds for a person
    (``claunch cflow2 extend --visits``). Only this instance waits.

    When ``node`` is the body of a loop that declares ``visit_hold``
    (claunch-fb1ej), the hold carries that policy: its raises, its release,
    and a deadline after which :func:`_tick_time` applies the release."""
    key = node_key(node)
    inst = r.inst[iid]
    inst["await"] = AW_LIMIT
    inst["frame"]["visit_limit"] = True
    visits = _visits_counted(r, iid, key)
    approval = {"kind": HOLD_VISIT, "instance": iid, "node": node.id,
                "label": shown_label(r.chart, node), "visits": visits,
                "max": _max_visits(r, key), "opened_at": r.now}
    approval.update(_visit_scope_view(r, iid, key))
    hold = _visit_hold_of(r, iid)
    if hold:
        approval["visit_hold"] = _visit_hold_view(hold, r.now)
        if hold.get("timeout"):
            inst["frame"]["release_at"] = r.now + float(hold["timeout"])
    r.state.setdefault("approvals", []).append(approval)
    r.emit("waiting", node=node.id, instance=iid, kind=HOLD_VISIT, visits=visits,
           max=approval["max"])


def _visit_release(r: Run, iid: str, by: str) -> None:
    """Release a visit limit parked on a loop body (claunch-fb1ej): write the
    loop's ``visit_hold.release`` input false and finish the parked body
    ``ok`` without running it, so the loop's guard -- read again as the body
    finishes -- ends the loop normally. ``by`` is who released it: the
    person (``user``) or the hold's own timeout (``timeout``)."""
    n = r.node_of(iid)
    key = node_key(n)
    hold = _visit_hold_of(r, iid) or {}
    name = hold.get("release")
    if not name:
        raise FlowError(f"{shown_label(r.chart, n) or n.id}: its visit limit declares no "
                        f"release (loop.limit_hold.release); extend or stop it")
    inst = r.inst[iid]
    inst["await"] = None
    inst["frame"].pop("visit_limit", None)
    inst["frame"].pop("release_at", None)
    r.state["approvals"] = [a for a in r.state.get("approvals", [])
                            if a.get("instance") != iid]
    _release_input(r, name, by)
    r.emit("selected", node=n.id, instance=iid, option="release", by=by, kind=HOLD_VISIT)
    _visit_budget_reset(r, n)
    _complete(r, iid, ir.OUTCOME_OK,
              {"reason": "visit_limit", "released": name, "by": by,
               "visits": r.state["visits"].get(key)})


def _release_input(r: Run, name: str, by: str) -> None:
    """Write the start input ``name`` false, journaled as written by ``by``."""
    data = r.state.setdefault("data", {})
    current = dict(data.get("inputs") or {})
    was = current.get(name)
    current[name] = False
    data["inputs"] = current
    r.emit("input_set", name=name, value=False, by=by)
    r.events[-1]["was"] = was


def _loop_release(r: Run, iid: str, by: str) -> None:
    """Release a loop parked on its ``loop_limit`` (claunch-1ltj1): write the
    loop's ``limit_hold.release`` input false and finish the loop ``ok`` with
    its last value, the way its guard turning false after that iteration
    would have. ``by`` is the person (``user``) or the hold's ``timeout``."""
    n = r.node_of(iid)
    hold = _limit_hold_of_node(n) or {}
    name = hold.get("release")
    if not name:
        raise FlowError(f"{shown_label(r.chart, n) or n.id}: its loop limit declares no "
                        f"release (loop.limit_hold.release); extend or stop it")
    frame = r.inst[iid]["frame"]
    _clear_limit(r, iid)
    _release_input(r, name, by)
    r.emit("selected", node=n.id, instance=iid, option="release", by=by, kind=HOLD_LOOP)
    if n.get("mode") == ir.LOOP_FOREACH:
        _complete(r, iid, ir.OUTCOME_OK, list(frame.get("values") or []))
    else:
        _complete(r, iid, ir.OUTCOME_OK, frame.get("last"))


def _visit_budget_reset(r: Run, body: ir.Node) -> None:
    """Give a released loop body a fresh visit budget (claunch-fb1ej): the
    body and every node under it may again be entered ``max_visits`` times
    from now on, so a later run of the same loop (its input turned back on)
    runs its body instead of parking on the limit it already reached.

    ``visits`` keeps the counts -- ``$visits`` reads them and the dashboard
    shows them -- and ``visit_extra`` rises to ``visits`` (never lowered: a
    raise a person gave earlier stays), so the limit ``base + visit_extra``
    sits ``base`` entries above the count reached. Visit counts are per node
    key across the run, so a node under the body that is also entered from
    outside it gets the same raise on that outside path."""
    base = (r.chart.meta or {}).get("max_visits")
    try:
        base = ir.DEFAULT_MAX_VISITS if base is None else int(base)
    except (TypeError, ValueError):
        base = ir.DEFAULT_MAX_VISITS
    if base == 0:
        return
    visits = r.state.get("visits") or {}
    extra = r.state.setdefault("visit_extra", {})
    for node in ir.subtree_nodes(r.chart, body.id):
        key = node_key(node)
        need = int(visits.get(key) or 0)
        if need > int(extra.get(key) or 0):
            extra[key] = need


def _enter_child(r: Run, parent: str, node_id: Optional[str], role: str,
                 env: Optional[Dict[str, Any]] = None) -> Optional[str]:
    if not node_id:
        return None
    return _enter(r, node_id, parent, role, env)


def _en_task(r: Run, iid: str, node: ir.Node) -> None:
    if node.get("ask"):
        _open_ask(r, iid, node)
        return
    if ir.EXEC_ENGINE in (node.executor or ()):
        # claunch-vrlus.1: the engine already ran the node's enter steps
        # (``do:`` at enter, above in _enter_body) and nobody is asked to
        # report -- the node is finished here, with what its steps bound.
        # claunch-u7zh7: ``value:`` builds the result from expressions over
        # what the steps bound (data) and earlier results; without it the
        # result value stays None as before.
        value = None
        spec = node.get("value")
        if spec is not None:
            try:
                value = _values(r, iid, spec)
            except expr_mod.ExprError as exc:
                _complete(r, iid, ir.OUTCOME_FAIL,
                          {"reason": f"value of {node.label or node.id}: {exc}"})
                return
            problems = validate_result(
                returns_of(node), ir.OUTCOME_OK, value,
                qtypes=(r.chart.meta or {}).get("question_types"),
                params=r.env(iid).get("params"))
            if problems:
                _complete(r, iid, ir.OUTCOME_FAIL,
                          {"reason": f"value of {node.label or node.id} refused: "
                                     + "; ".join(problems)})
                return
            # claunch-u7zh7.1: resolve commit-typed fields the way a report
            # does (_check_report), so a short hash in a value map is stored
            # as the full hash the checkout names.
            try:
                value = resolve_commits(
                    returns_of(node), ir.OUTCOME_OK, value, _commit_checkout(r))
            except FlowError as exc:
                _complete(r, iid, ir.OUTCOME_FAIL,
                          {"reason": f"value of {node.label or node.id} refused: {exc}"})
                return
        r.emit("engine_done", node=node.id, instance=iid,
               label=shown_label(r.chart, node))
        _complete(r, iid, ir.OUTCOME_OK, value)
        return
    r.inst[iid]["await"] = AW_TASK


#: frame key holding the seconds an instance read from a start input at its
#: entry (claunch-jzqu7.2); every later reader takes this value
SECONDS_AT_ENTRY = "seconds_at_entry"


def _entry_seconds(r: Run, iid: str, node: ir.Node) -> Tuple[Optional[float], Optional[str]]:
    """The ``seconds`` of a timeout or wait instance, decided at its entry.

    A number in the definition is that number. A start input reference
    (``seconds: "$data.inputs.<name>"``, claunch-jzqu7.2) reads the input
    once and keeps the value on the frame: a later change of the input does
    not move a deadline already running. A value that is not a non-negative
    number (empty, negative, a bool, text) takes the input's declared
    default, journaled ``seconds_fallback``; with no usable default the
    answer is ``(None, reason)`` and the caller ends the node ``fail`` --
    an unusable value never becomes 0 seconds, which would end the wait at
    once. Returns ``(seconds, None)`` or ``(None, reason)``."""
    from .frontend import seconds_value_ok

    name = node.get("seconds_input")
    if not name:
        seconds = node.get("seconds")
        return (None if seconds is None else float(seconds)), None
    frame = r.inst[iid]["frame"]
    if frame.get(SECONDS_AT_ENTRY) is not None:
        return float(frame[SECONDS_AT_ENTRY]), None
    got = ((r.state.get("data") or {}).get("inputs") or {}).get(name)
    if seconds_value_ok(got):
        used = float(got)
    else:
        decl = ((r.chart.meta or {}).get("inputs") or {}).get(name) or {}
        default = decl.get("default")
        what = "timeout.seconds" if node.type == ir.T_TIMEOUT else "wait.seconds"
        if not seconds_value_ok(default):
            return None, (f"{what}: input {name!r} is {got!r}, not a non-negative number, "
                          f"and it declares no default to use instead")
        used = float(default)
        r.emit("seconds_fallback", node=node.id, instance=iid, input=name, used=used)
        r.events[-1]["got"] = got  # kept when empty: what the input held
    frame[SECONDS_AT_ENTRY] = used
    return used, None


def _frame_seconds(r: Run, iid: str, node: ir.Node) -> Any:
    """The ``seconds`` instance ``iid`` runs with, after its entry: what it
    read from a start input (:func:`_entry_seconds`), else the definition's
    number."""
    frame = (r.inst.get(iid) or {}).get("frame") or {}
    if node.get("seconds_input") and frame.get(SECONDS_AT_ENTRY) is not None:
        return frame[SECONDS_AT_ENTRY]
    return node.get("seconds")


def _en_wait(r: Run, iid: str, node: ir.Node) -> None:
    inst = r.inst[iid]
    seconds, bad = _entry_seconds(r, iid, node)
    if bad:
        _complete(r, iid, ir.OUTCOME_FAIL, {"reason": bad})
        return
    inst["await"] = AW_WAIT
    frame = inst["frame"]
    extra: Dict[str, Any] = {}
    if seconds is not None:
        seconds = float(seconds)
        if node.get("seconds_pace"):
            # the n-th window in a row with no other outcome between them is
            # seconds x fib(n): 600, 600, 1200, 1800 ... (claunch-az237.16)
            step = int((r.state.get(WAIT_SECONDS_STEPS) or {}).get(node_key(node)) or 0)
            seconds = paced_seconds(seconds, node.get("seconds_pace"), step + 1)
            extra["seconds_now"] = seconds
        frame["entered"] = r.now
        if node.get("park") is not None and _pause_flag(r, iid, node, node.get("park")):
            # parked: no end of its own (claunch-2ybw3.3)
            frame["parked"] = True
            seconds = None
            extra["parked"] = True
            _backoff_record(r, iid, node, None, None)
        elif node.get("backoff"):
            seconds = _backoff_enter(r, iid, node)
            extra["backoff"] = seconds
        if seconds is not None:
            frame["due"] = r.now + seconds
            frame["pause"] = seconds
    frame["last_poll"] = None
    if node.get("seconds_input"):
        extra["seconds_input"] = node.get("seconds_input")
    r.emit("waiting", node=node.id, instance=iid, kind="wait",
           describe=node.get("describe"), probe=node.get("probe"),
           seconds=_frame_seconds(r, iid, node), **extra)
    if node.get("wake"):
        _wake_on_entry(r, iid, node)


def _pause_flag(r: Run, iid: str, node: ir.Node, text: str) -> bool:
    """A ``wait.park`` expression at entry; an expression that does not
    evaluate does not park (the pause keeps its timer) and is journaled."""
    try:
        return expr_mod.truthy(_eval(r, iid, text))
    except expr_mod.ExprError as exc:
        r.emit("wait_expr_error", node=node.id, instance=iid, what="park", error=str(exc))
        return False


def _backoff_key(r: Run, iid: str, node: ir.Node) -> Optional[str]:
    """The ``wait.backoff.same`` value at entry, canonical JSON; ``None``
    when it does not evaluate or is null (never equal: the pause is the
    base one)."""
    text = (node.get("backoff") or {}).get("same")
    try:
        value = _eval(r, iid, text)
    except expr_mod.ExprError as exc:
        r.emit("wait_expr_error", node=node.id, instance=iid, what="backoff.same",
               error=str(exc))
        return None
    if value is None:
        return None
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _backoff_record(r: Run, iid: str, node: ir.Node, key: Optional[str],
                    seconds: Optional[float]) -> None:
    recs = r.state.setdefault(WAIT_BACKOFF, {})
    recs[node.id] = {"key": key, "seconds": seconds, "fired": False,
                     "person": int(r.state.get(PERSON_SEQ) or 0), "instance": iid,
                     "at": r.now}


def _backoff_enter(r: Run, iid: str, node: ir.Node) -> float:
    """The length of this ``wait.backoff`` pause (claunch-2ybw3.3). It grows
    by ``factor`` up to ``max`` only when the previous pause of the node
    ended on its own timer (``fired``: no other branch of the race won), no
    person acted on the run since (``person``), and ``same`` is the value
    it was then. Anything else starts over from ``seconds``."""
    spec = node.get("backoff") or {}
    base = float(node.get("seconds"))
    key = _backoff_key(r, iid, node)
    prev = (r.state.get(WAIT_BACKOFF) or {}).get(node.id) or {}
    grow = (bool(prev.get("fired")) and key is not None and prev.get("key") == key
            and int(prev.get("person") or 0) == int(r.state.get(PERSON_SEQ) or 0)
            and prev.get("seconds") is not None)
    seconds = (min(float(prev["seconds"]) * float(spec.get("factor") or 2),
                   float(spec.get("max") or base)) if grow else base)
    _backoff_record(r, iid, node, key, seconds)
    return seconds


def _backoff_fired(r: Run, iid: str, node: ir.Node) -> None:
    """The pause ``iid`` ended on its own timer: the next entry of the
    node may grow (a parked pause woken after a restart does not count)."""
    rec = (r.state.get(WAIT_BACKOFF) or {}).get(node.id)
    if rec is not None and rec.get("instance") == iid and rec.get("seconds") is not None:
        rec["fired"] = True


def _person_acted(r: Run) -> None:
    """A person acted on the run (claunch-2ybw3.3): count it, and bring a
    ``wait.backoff`` pause that is running longer than its base back to
    the base, measured from its entry -- a person's input is an event the
    run should look at soon, as it would after a message to the driver."""
    r.state[PERSON_SEQ] = int(r.state.get(PERSON_SEQ) or 0) + 1
    # fibonacci pacing starts over too (claunch-az237.15): paced choice
    # windows and probe polls are back at their base interval
    if r.state.get(WINDOW_STEPS):
        r.state[WINDOW_STEPS] = {}
    for iid, inst in r.inst.items():
        if inst.get("await") != AW_WAIT:
            continue
        node = r.chart.node(inst["node"])
        frame = inst.get("frame") or {}
        if node.get("poll_pace") and int(frame.get("poll_step") or 0) > 0:
            frame["poll_step"] = 0
            frame.pop("poll_key", None)
            r.emit("wait_reset", node=node.id, instance=iid, poll=node.get("poll"),
                   why="person")
        if not node.get("backoff") or frame.get("due") is None:
            continue
        base = float(node.get("seconds"))
        if float(frame.get("pause") or base) <= base:
            continue
        start = float(frame.get("entered") or r.now)
        frame["due"] = min(float(frame["due"]), start + base)
        frame["pause"] = base
        rec = (r.state.get(WAIT_BACKOFF) or {}).get(node.id)
        if rec is not None and rec.get("instance") == iid:
            rec["seconds"] = base
            rec["person"] = int(r.state[PERSON_SEQ])
        r.emit("wait_reset", node=node.id, instance=iid, seconds=base, why="person")


def _en_seq(r: Run, iid: str, node: ir.Node) -> None:
    children = node.get("children") or []
    r.inst[iid]["frame"]["idx"] = 0
    if not children:
        _complete(r, iid, ir.OUTCOME_OK, None)
        return
    _enter_child(r, iid, children[0], "seq")


def _en_cond(r: Run, iid: str, node: ir.Node) -> None:
    for i, br in enumerate(node.get("branches") or []):
        try:
            hit = _guard(r, iid, br.get("guard"))
        except expr_mod.ExprError as exc:
            _complete(r, iid, ir.OUTCOME_FAIL, {"reason": f"cond guard error: {exc}"})
            return
        if hit:
            r.inst[iid]["frame"]["branch"] = i
            _enter_child(r, iid, br.get("child"), "branch")
            return
    _complete(r, iid, ir.OUTCOME_FAIL, {"reason": "no cond branch matched and no else"})


def _en_choose(r: Run, iid: str, node: ir.Node) -> None:
    r.inst[iid]["await"] = AW_CHOOSE
    r.emit("waiting", node=node.id, instance=iid, kind="choose",
           chooser=ir.chooser_name(node))
    if ir.CHOOSER_USER in ir.chooser_set(node):
        _gate_open_choice(r, iid, node)


def _en_par(r: Run, iid: str, node: ir.Node) -> None:
    frame = r.inst[iid]["frame"]
    frame["results"] = {}
    frame["order"] = []
    for name, child in (node.get("branches") or {}).items():
        if not r.alive(iid) or frame.get("decided"):
            return
        _enter_child(r, iid, child, f"branch:{name}")


def _en_timeout(r: Run, iid: str, node: ir.Node) -> None:
    frame = r.inst[iid]["frame"]
    seconds, bad = _entry_seconds(r, iid, node)
    if bad:
        # the body does not start: no deadline that ends it at once
        _complete(r, iid, ir.OUTCOME_FAIL, {"reason": bad})
        return
    frame["deadline"] = r.now + float(seconds or 0)
    frame["phase"] = "body"
    _enter_child(r, iid, node.get("child"), "body")


# -- mutex (docs 2.17.2, claunch-az237.11.2) -------------------------------------


def _resource_owner(r: Run, iid: str) -> Dict[str, Any]:
    return {"cwd": str(r.store.cwd), "scope": r.store.scope, "instance": iid,
            "run": r.state.get("run_id"), "session": acting_session(r.state)}


def _resource_oid(r: Run, iid: str) -> str:
    return res_mod.owner_id(r.store.cwd, r.store.scope, iid)


#: Parent-link key (a callee's or a nested delegation run's ``parent``): the
#: owner ids of the mutex blocks that held their key around the calling
#: instance when the call opened, its own callers' included (docs 2.17.2
#: "호출 경계", claunch-az237.11.10). Copied when the call opens -- the
#: caller is mid-transaction then (an inline callee enters its body before
#: the caller saves), so the caller's state on disk is not what is read.
LINK_MUTEX_HOLDERS = "mutex_holders"


def _mutex_ancestors(r: Run, iid: str) -> List[str]:
    """Owner ids of the mutex blocks that enclose ``iid`` and hold their key:
    this run's, then those its parent link carries -- the blocks of callers
    that wait on this run. What a re-entry and the wait-graph cycle are read
    from."""
    out: List[str] = []
    held = r.state.get("resources") or {}
    cur = r.inst[iid].get("parent")
    while cur is not None and cur in r.inst:
        if (held.get(cur) or {}).get("status") == "held":
            out.append(_resource_oid(r, cur))
        cur = r.inst[cur].get("parent")
    for oid in (r.state.get("parent") or {}).get(LINK_MUTEX_HOLDERS) or []:
        if oid not in out:
            out.append(str(oid))
    return out


def _link_holders(r: Run, iid: str, *, waits: bool = True) -> Dict[str, Any]:
    """The ``mutex_holders`` entry of a link opened from ``iid``: empty when
    the opener does not wait for the run it opens -- an ``async`` invoke
    that forks, whose block goes on and may release the key while the
    callee runs. An async invoke that runs inline runs first, the caller
    waiting (d-async-fallback): it carries them like a synchronous call."""
    if not waits:
        return {}
    holders = _mutex_ancestors(r, iid)
    return {LINK_MUTEX_HOLDERS: holders} if holders else {}


def _mutex_key(r: Run, iid: str, node: ir.Node) -> Optional[str]:
    """The table key of this entry, or ``None`` when the name does not
    render (a reference that is null or fails)."""
    name = render(str(node.get("name") or ""), r.env(iid)).strip()
    if not name or "${" in name:
        return None
    return res_mod.make_key(str(node.get("scope") or res_mod.SCOPE_RUN), name,
                            cwd=r.store.cwd, slot=str(r.store.dir),
                            session=acting_session(r.state) or store_mod.session_of(r.store.scope))


def _en_mutex(r: Run, iid: str, node: ir.Node) -> None:
    frame = r.inst[iid]["frame"]
    key = _mutex_key(r, iid, node)
    if key is None:
        _complete(r, iid, ir.OUTCOME_FAIL,
                  {"reason": f"mutex name {node.get('name')!r} does not render to a key"})
        return
    wait = float(node.get("wait") or 0)
    deadline = r.now + wait
    frame.update({"key": key, "deadline": deadline, "phase": "wait"})
    ancestors = _mutex_ancestors(r, iid)
    r.emit("resource_requested", node=node.id, instance=iid, key=key, wait=wait)
    try:
        ans = res_mod.request(key, _resource_owner(r, iid), ancestors=ancestors,
                              deadline=deadline)
    except res_mod.TableError as exc:
        _complete(r, iid, ir.OUTCOME_FAIL, {"reason": str(exc), "key": key})
        return
    result = ans.get("result")
    if result == res_mod.GRANTED:
        _mutex_granted(r, iid, node)
    elif result == res_mod.REENTRY:
        r.emit("resource_reentry", node=node.id, instance=iid, key=key)
        _complete(r, iid, ir.OUTCOME_LOCK_REENTRY, {"key": key})
    elif result == res_mod.DEADLOCK:
        # DECISION B: no wait is registered; it ends the way a wait that ran
        # out ends (else, or lock_timeout) -- no outcome name of its own
        r.emit("resource_deadlock", node=node.id, instance=iid, key=key, cycle=ans.get("cycle"))
        _mutex_no_lock(r, iid, node, {"key": key, "deadlock": ans.get("cycle")})
    elif wait <= 0:
        # ``wait: 0``: no queue -- the request just written is withdrawn
        r.resource_releases.append((key, _resource_oid(r, iid), iid))
        r.emit("resource_timeout", node=node.id, instance=iid, key=key, wait=wait)
        _mutex_no_lock(r, iid, node, {"key": key, "wait": wait})
    else:
        r.state.setdefault("resources", {})[iid] = {"key": key, "status": "waiting",
                                                     "since": r.now, "deadline": deadline}
        r.inst[iid]["await"] = AW_RESOURCE
        r.emit("waiting", node=node.id, instance=iid, kind=AW_RESOURCE, key=key,
               position=ans.get("position"), holder=ans.get("holder"))


def _mutex_granted(r: Run, iid: str, node: ir.Node) -> None:
    inst = r.inst[iid]
    frame = inst["frame"]
    inst["await"] = None
    r.state.setdefault("resources", {})[iid] = {"key": frame["key"], "status": "held",
                                                 "since": r.now}
    frame["phase"] = "body"
    r.emit("resource_granted", node=node.id, instance=iid, key=frame["key"])
    _enter_child(r, iid, node.get("child"), "body")


def _mutex_no_lock(r: Run, iid: str, node: ir.Node, value: Dict[str, Any]) -> None:
    """The body will not run: ``else`` when declared, else ``lock_timeout``."""
    inst = r.inst[iid]
    inst["await"] = None
    frame = inst["frame"]
    frame["phase"] = "else"
    if node.get("else_child"):
        _enter_child(r, iid, node.get("else_child"), "else", {"prev": value})
    else:
        _complete(r, iid, ir.OUTCOME_LOCK_TIMEOUT, value)


def _resource_leave(r: Run, iid: str) -> None:
    """``iid`` is leaving (any way: ok, non-ok, cancel, return, abort): its
    hold or place in the queue goes with this transaction's save."""
    rec = (r.state.get("resources") or {}).pop(iid, None)
    if not rec:
        return
    r.resource_releases.append((rec["key"], _resource_oid(r, iid), iid))
    if rec.get("status") == "held":
        r.emit("resource_released", instance=iid, key=rec["key"])


def _apply_resource_releases(r: Run) -> None:
    """Write this transaction's releases to the table (called by save,
    before the commit). One that cannot be written stays on the run as
    ``release_pending`` and the clock's next pass tries it again."""
    todo, r.resource_releases = r.resource_releases, []
    if not todo:
        return
    pending = r.state.setdefault("release_pending", [])
    for key, oid, iid in todo:
        try:
            res_mod.release(key, oid)
        except res_mod.TableError as exc:
            if not any(p.get("key") == key and p.get("owner") == oid for p in pending):
                pending.append({"key": key, "owner": oid, "instance": iid,
                                "error": str(exc), "since": r.now})
                r.emit("resource_release_pending", instance=iid, key=key, error=str(exc))
    if not pending:
        r.state.pop("release_pending", None)


def _retry_release_pending(r: Run) -> int:
    pending = r.state.get("release_pending") or []
    if not pending:
        return 0
    left = []
    for rec in pending:
        try:
            res_mod.release(rec["key"], rec["owner"])
        except res_mod.TableError as exc:
            rec["error"] = str(exc)
            left.append(rec)
            continue
        r.emit("resource_released", instance=rec.get("instance"), key=rec["key"], retried=True)
    if left:
        r.state["release_pending"] = left
    else:
        r.state.pop("release_pending", None)
    return len(pending) - len(left)


def retry_release_pending(cwd: Optional[str], scope: Optional[str],
                          now: Optional[float] = None) -> int:
    """The clock's retry of a finished run's ``release_pending`` (a live
    run retries at its own tick). Returns how many were written."""
    st = RunStore(cwd, scope)
    with st.lock():
        r = Run.load(st, now)
        done = _retry_release_pending(r)
        if done:
            r.save()
    return done


def _mutex_tick(r: Run, iid: str, node: ir.Node) -> bool:
    """A queued mutex at a pass: granted -> the body; past its deadline ->
    else / lock_timeout. True when it moved."""
    frame = r.inst[iid]["frame"]
    key = frame.get("key")
    oid = _resource_oid(r, iid)
    try:
        ans = res_mod.poll(key, oid)
    except res_mod.TableError:
        return False
    if ans.get("result") == res_mod.GRANTED:
        _mutex_granted(r, iid, node)
        return True
    if r.now >= float(frame.get("deadline") or 0):
        (r.state.get("resources") or {}).pop(iid, None)
        r.resource_releases.append((key, oid, iid))
        r.emit("resource_timeout", node=node.id, instance=iid, key=key, wait=node.get("wait"))
        _mutex_no_lock(r, iid, node, {"key": key, "wait": node.get("wait")})
        return True
    if ans.get("result") == res_mod.MISSING:
        # the queue dropped it (its session ended, or a revalidation found
        # the run not waiting): the wait is over, the way a wait that ran
        # out is -- asking again would queue a run nobody drives
        (r.state.get("resources") or {}).pop(iid, None)
        r.emit("resource_timeout", node=node.id, instance=iid, key=key, lost=True)
        _mutex_no_lock(r, iid, node, {"key": key, "lost": True})
        return True
    return False


def _en_try(r: Run, iid: str, node: ir.Node) -> None:
    r.inst[iid]["frame"]["phase"] = "body"
    _enter_child(r, iid, node.get("child"), "body")


def _en_group(r: Run, iid: str, node: ir.Node) -> None:
    frame = r.inst[iid]["frame"]
    frame.update({"phase": "do", "members": [], "results": {}, "order": [], "do": None})
    _enter_child(r, iid, node.get("child"), "do")


def _scope_params(r: Run, iid: str, node: ir.Node) -> bool:
    """Bind a scope's ``params`` (its ``with_`` evaluated in the caller's
    environment; a group member also gets the fork's ``with``)."""
    inst = r.inst[iid]
    # the call site's environment: a spliced block runs in it (docs 2.2)
    inst["frame"]["caller_env"] = dict(inst["env"])
    params: Dict[str, Any] = {}
    if inst["role"] == "member":
        params.update(inst["env"].get("params") or {})
    try:
        params.update(_values(r, iid, node.get("with_")))
    except expr_mod.ExprError as exc:
        _complete(r, iid, ir.OUTCOME_FAIL, {"reason": f"call arguments: {exc}"})
        return False
    for name, decl in (node.get("params") or {}).items():
        if params.get(name) is not None:
            continue  # null is no value: the default applies
        decl = decl or {}
        # A required param without a value never gets here: a call site is
        # checked by the compiler, a group member by :func:`fork`.
        params[name] = json.loads(json.dumps(decl["default"])) if "default" in decl else None
    inst["env"]["params"] = params
    return True


def _en_scope(r: Run, iid: str, node: ir.Node) -> None:
    _enter_child(r, iid, node.get("child"), "body")


def _en_control(r: Run, iid: str, node: ir.Node) -> None:
    op = node.get("op")
    if op == ir.CTL_RAISE:
        _complete(r, iid, str(node.get("outcome")), None)
        return
    sig: Dict[str, Any] = {"op": op, "target": node.get("target"), "from": node.id}
    if op == ir.CTL_RETURN:
        try:
            sig["value"] = _values(r, iid, node.get("value"))
        except expr_mod.ExprError as exc:
            _complete(r, iid, ir.OUTCOME_FAIL, {"reason": f"return value: {exc}"})
            return
        sig["outcome"] = node.get("outcome") or ir.OUTCOME_OK
    _propagate(r, iid, sig)


# -- loops -----------------------------------------------------------------


def _loop_cap(r: Run, iid: str) -> int:
    """The limit a person sees: the loop's ``max`` plus what was extended
    since the count was last reset."""
    node = r.node_of(iid)
    return int(node.get("max") or 1) + int(r.inst[iid]["frame"].get("extra") or 0)


def _loop_count(frame: Dict[str, Any]) -> int:
    """Iterations run since the count was last reset (``extend_loop(reset=True)``).
    ``iter`` itself keeps counting: it indexes a foreach's items and is a
    retry's ``attempt``."""
    return int(frame.get("iter") or 0) - int(frame.get("base") or 0)


def _loop_max(r: Run, iid: str) -> int:
    """The bound ``iter`` is compared against."""
    return _loop_cap(r, iid) + int(r.inst[iid]["frame"].get("base") or 0)


def _en_loop(r: Run, iid: str, node: ir.Node) -> None:
    frame = r.inst[iid]["frame"]
    frame.update({"iter": 0, "base": 0, "values": [], "extra": 0, "phase": "body",
                  "last": None})
    mode = node.get("mode")
    if mode == ir.LOOP_FOREACH:
        try:
            items = _eval(r, iid, node.get("items"))
        except expr_mod.ExprError as exc:
            _complete(r, iid, ir.OUTCOME_FAIL, {"reason": f"foreach.in: {exc}"})
            return
        if items is None:
            items = []
        if isinstance(items, dict):
            items = list(items)
        if not isinstance(items, list):
            _complete(r, iid, ir.OUTCOME_FAIL,
                      {"reason": f"foreach.in must be a list, got {type(items).__name__}"})
            return
        frame["items"] = items
        if not items:
            _complete(r, iid, ir.OUTCOME_OK, [])
            return
        if node.get("parallel"):
            frame["results"] = {}
            if len(items) > _loop_max(r, iid):
                frame["phase"] = "limit_par"
                _loop_limit(r, iid)
                return
            _foreach_par_start(r, iid)
            return
        _loop_iterate(r, iid)
        return
    if mode == ir.LOOP_WHILE:
        try:
            go = _guard(r, iid, node.get("guard"))
        except expr_mod.ExprError as exc:
            _complete(r, iid, ir.OUTCOME_FAIL, {"reason": f"loop guard: {exc}"})
            return
        if not go:
            _complete(r, iid, ir.OUTCOME_OK, None)
            return
    _loop_iterate(r, iid)


def _item_env(node: ir.Node, item: Any) -> Dict[str, Any]:
    env: Dict[str, Any] = {"item": item}
    as_name = node.get("as_name")
    if as_name and as_name != "item":
        env["vars"] = {as_name: item}
    return env


def _loop_iterate(r: Run, iid: str) -> None:
    node = r.node_of(iid)
    frame = r.inst[iid]["frame"]
    if frame["iter"] >= _loop_max(r, iid):
        _loop_limit(r, iid)
        return
    frame["iter"] += 1
    frame["phase"] = "body"
    if node.get("rounds") is True:
        rnd = _round_begin(r, frame)
        if frame["iter"] >= 2:
            _round_reset_inputs(r, rnd)
    env: Dict[str, Any] = {}
    if node.get("mode") == ir.LOOP_FOREACH:
        env = _item_env(node, frame["items"][frame["iter"] - 1])
    if node.get("mode") == ir.LOOP_RETRY:
        env["vars"] = dict(env.get("vars") or {})
        env["vars"]["attempt"] = frame["iter"]
        env["prev"] = frame.get("last")
    _enter_child(r, iid, node.get("child"), "body", env)


#: ``state`` key: how many rounds the run has started, across every instance
#: of its ``rounds: true`` loop (claunch-t9m6j.1). It only grows.
ROUND_SEQ = "round_seq"


def _round_begin(r: Run, frame: Dict[str, Any]) -> int:
    """Count the round a ``rounds: true`` loop starts and return its number.

    The number belongs to the run, not to the loop instance: a forced move
    back into the loop after it ended (``_seat``) makes a new instance whose
    ``iter`` starts at 1 again, and ``extend_loop(reset=True)`` moves ``base``
    up, so ``iter - base`` goes back to 1 in both. A record keyed by (run,
    round) -- the plan store seals a round and does not open it again -- then
    names a round the run already used (claunch-t9m6j: gate plan-waiting read
    run round 1 against plan round 3). A run started before this counter
    existed has none; the first round it starts afterwards takes over its
    loop count, so the number does not drop there either.
    """
    seen = int(frame.get("iter") or 0) - int(frame.get("base") or 0)
    rnd = max(int(r.state.get(ROUND_SEQ) or 0) + 1, seen)
    r.state[ROUND_SEQ] = rnd
    return rnd


#: ``by`` of the ``input_set`` a round's start writes (docs/cflow-v2.md 2.6).
BY_ROUND_RESET = "round-reset"
#: ``by`` of the ``input_set`` a lock writes into the input it holds.
BY_LOCK = "lock"


def _round_reset_inputs(r: Run, new_round: int) -> None:
    """Write the ``round_reset`` values of the start inputs as a ``rounds:
    true`` loop starts round ``new_round`` (>= 2), and the values the inputs'
    locks then hold. An input a person wrote during the round that just
    ended (``state.input_writes``) keeps that write."""
    from . import inputs as inputs_mod

    decls = (r.chart.meta or {}).get("inputs") or {}
    if not any(d.get("round_reset") is not None for d in decls.values()):
        return
    data = r.state.setdefault("data", {})
    current = dict(data.get("inputs") or {})
    writes = r.state.get("input_writes") or {}
    keep = [n for n, rnd in writes.items() if rnd == new_round - 1]
    resets = inputs_mod.round_resets(decls, current, keep)
    if not resets:
        return
    merged = {**current, **resets}
    locks = inputs_mod.forced(decls, merged)
    merged.update(locks)
    for name, value in list(resets.items()) + list(locks.items()):
        r.emit("input_set", name=name, value=value,
               by=BY_LOCK if name in locks else BY_ROUND_RESET, round=new_round)
        r.events[-1]["was"] = current.get(name)
    data["inputs"] = merged


def _foreach_par_start(r: Run, iid: str) -> None:
    node = r.node_of(iid)
    frame = r.inst[iid]["frame"]
    frame["phase"] = "body"
    frame["iter"] = len(frame["items"])
    for i, item in enumerate(list(frame["items"])):
        if not r.alive(iid) or frame.get("decided"):
            return
        _enter_child(r, iid, node.get("child"), f"item:{i}", _item_env(node, item))


def _loop_limit(r: Run, iid: str) -> None:
    node = r.node_of(iid)
    frame = r.inst[iid]["frame"]
    if frame.get("phase") != "limit_par":
        frame["phase"] = "limit"
    r.inst[iid]["await"] = AW_LIMIT
    approval = {
        "kind": "loop_limit", "instance": iid, "node": node.id,
        "label": shown_label(r.chart, node), "iterations": _loop_count(frame),
        "max": _loop_cap(r, iid), "mode": node.get("mode"),
        # when the run started waiting on a person (claunch-l9znm.1): the
        # notification's age is this stamp, not when a browser first saw it
        "opened_at": r.now,
    }
    gate = node.get("self_answer") or None
    if gate:
        # A hold the driver may open itself, once its check passes
        # (claunch-9poqc): the card keeps the person a person's, and says
        # out loud that a machine check also stands on it.
        approval["self_answer"] = {"describe": gate.get("describe") or "",
                                   "tool": "flow_extend"}
    hold = _limit_hold_of_node(node)
    if hold:
        # the loop's own answers to this card (claunch-1ltj1): its raises,
        # the input a release turns off, the timeout that applies the release
        approval["limit_hold"] = _visit_hold_view(hold, r.now)
        if hold.get("timeout") and hold.get("release"):
            frame["release_at"] = r.now + float(hold["timeout"])
    r.state.setdefault("approvals", []).append(approval)
    r.state["status"] = ST_WAITING
    r.state["reason"] = "loop_limit"
    event = {"node": node.id, "instance": iid, "kind": "loop_limit",
             "iterations": frame.get("iter"), "max": approval["max"]}
    if gate:
        event["self_answer"] = True
    r.emit("waiting", **event)


def _loop_body_done(r: Run, iid: str, outcome: str, value: Any) -> None:
    node = r.node_of(iid)
    frame = r.inst[iid]["frame"]
    mode = node.get("mode")
    frame["last"] = value
    if mode == ir.LOOP_RETRY:
        ok = outcome == ir.OUTCOME_OK
        if ok and node.get("guard") is not None:
            try:
                ok = _guard(r, iid, node.get("guard"))
            except expr_mod.ExprError as exc:
                _complete(r, iid, ir.OUTCOME_FAIL, {"reason": f"retry.until: {exc}"})
                return
        if ok:
            _complete(r, iid, ir.OUTCOME_OK, value)
            return
        if frame["iter"] >= _loop_max(r, iid):
            if outcome == ir.OUTCOME_OK or outcome == "continue":
                _complete(r, iid, ir.OUTCOME_FAIL,
                          {"reason": "retry attempts exhausted", "last": value})
            else:
                _complete(r, iid, outcome, value)
            return
        _loop_next(r, iid)
        return
    if outcome != ir.OUTCOME_OK:
        _complete(r, iid, outcome, value)
        return
    frame["values"].append(value)
    if mode == ir.LOOP_FOREACH:
        if frame["iter"] < len(frame["items"]):
            _loop_next(r, iid)
        else:
            _complete(r, iid, ir.OUTCOME_OK, frame["values"])
        return
    try:
        go = _guard(r, iid, node.get("guard"))
    except expr_mod.ExprError as exc:
        _complete(r, iid, ir.OUTCOME_FAIL, {"reason": f"loop guard: {exc}"})
        return
    if mode == ir.LOOP_UNTIL:
        go = not go
    if not go:
        _complete(r, iid, ir.OUTCOME_OK, value)
        return
    _loop_next(r, iid)


def _loop_next(r: Run, iid: str) -> None:
    """Between iterations: the limit, then ``between``, then ``every``."""
    node = r.node_of(iid)
    frame = r.inst[iid]["frame"]
    if node.get("mode") != ir.LOOP_RETRY and frame["iter"] >= _loop_max(r, iid):
        _loop_limit(r, iid)
        return
    _loop_between(r, iid)


def _loop_between(r: Run, iid: str) -> None:
    node = r.node_of(iid)
    frame = r.inst[iid]["frame"]
    if node.get("between"):
        frame["phase"] = "between"
        _enter_child(r, iid, node.get("between"), "between", {"prev": frame.get("last")})
        return
    _loop_pause(r, iid)


def _loop_pause(r: Run, iid: str) -> None:
    node = r.node_of(iid)
    frame = r.inst[iid]["frame"]
    every = node.get("every")
    if every:
        frame["phase"] = "pause"
        frame["resume_at"] = r.now + float(every)
        r.inst[iid]["await"] = AW_PAUSE
        r.emit("waiting", node=node.id, instance=iid, kind="pause", seconds=every)
        return
    _loop_iterate(r, iid)


def _loop_child_done(r: Run, iid: str, role: str, outcome: str, value: Any) -> None:
    node = r.node_of(iid)
    frame = r.inst[iid]["frame"]
    if role == "between":
        if outcome != ir.OUTCOME_OK:
            _complete(r, iid, outcome, value)
            return
        _loop_pause(r, iid)
        return
    if role.startswith("item:"):  # parallel foreach
        idx = int(role.split(":", 1)[1])
        frame["results"][str(idx)] = {"outcome": outcome, "value": value}
        if outcome != ir.OUTCOME_OK:
            frame["decided"] = True
            _cancel_children(r, iid, "foreach item failed")
            _complete(r, iid, outcome, value)
            return
        if len(frame["results"]) == len(frame["items"]):
            frame["decided"] = True
            values = [frame["results"][str(i)]["value"] for i in range(len(frame["items"]))]
            _complete(r, iid, ir.OUTCOME_OK, values)
        return
    _loop_body_done(r, iid, outcome, value)


# -- par / group settle ------------------------------------------------------


def _settle(mode: str, names: List[str], results: Dict[str, Dict[str, Any]],
            latest: Optional[str]) -> Optional[Tuple[str, Any]]:
    """Whether a parallel region is decided; ``(outcome, value)`` if so."""
    base, _, k = (mode or ir.SETTLE_ALL).partition(":")
    done = [n for n in names if n in results]
    oks = [n for n in done if results[n]["outcome"] == ir.OUTCOME_OK]
    every = len(done) == len(names)
    all_res = {n: results[n] for n in done}
    if base == ir.SETTLE_ALL:
        if latest is not None and results[latest]["outcome"] != ir.OUTCOME_OK:
            return results[latest]["outcome"], results[latest]["value"]
        if every:
            return ir.OUTCOME_OK, {n: results[n]["value"] for n in names}
        return None
    if base == ir.SETTLE_ALL_SETTLED:
        return (ir.OUTCOME_OK, all_res) if every else None
    if base == ir.SETTLE_RACE:
        if latest is not None:
            return results[latest]["outcome"], results[latest]["value"]
        return (ir.OUTCOME_OK, None) if every else None
    if base == ir.SETTLE_ANY:
        if latest is not None and results[latest]["outcome"] == ir.OUTCOME_OK:
            return ir.OUTCOME_OK, results[latest]["value"]
        if every:
            return (ir.OUTCOME_FAIL, {"reason": "no branch succeeded", "results": all_res}) \
                if names else (ir.OUTCOME_OK, None)
        return None
    if base == ir.SETTLE_QUORUM:
        need = int(k or 1)
        if len(oks) >= need:
            return ir.OUTCOME_OK, {n: results[n]["value"] for n in oks}
        if len(oks) + (len(names) - len(done)) < need:
            return ir.OUTCOME_FAIL, {"reason": f"quorum {need} unreachable", "results": all_res}
        return None
    return (ir.OUTCOME_OK, all_res) if every else None


def _settle_final(mode: str, names: List[str], results: Dict[str, Dict[str, Any]],
                  order: List[str]) -> str:
    """A group's outcome once every member finished (``order`` = finishing order)."""
    if not names:
        return ir.OUTCOME_OK
    base, _, k = (mode or ir.SETTLE_ALL_SETTLED).partition(":")
    seq = [n for n in order if n in names]
    oks = [n for n in seq if results[n]["outcome"] == ir.OUTCOME_OK]
    if base == ir.SETTLE_ALL:
        bad = [n for n in seq if results[n]["outcome"] != ir.OUTCOME_OK]
        return results[bad[0]]["outcome"] if bad else ir.OUTCOME_OK
    if base == ir.SETTLE_RACE:
        return results[seq[0]]["outcome"]
    if base == ir.SETTLE_ANY:
        return ir.OUTCOME_OK if oks else ir.OUTCOME_FAIL
    if base == ir.SETTLE_QUORUM:
        return ir.OUTCOME_OK if len(oks) >= int(k or 1) else ir.OUTCOME_FAIL
    return ir.OUTCOME_OK


def _par_child_done(r: Run, iid: str, role: str, outcome: str, value: Any) -> None:
    node = r.node_of(iid)
    frame = r.inst[iid]["frame"]
    name = role.split(":", 1)[1]
    frame["results"][name] = {"outcome": outcome, "value": value}
    frame["order"].append(name)
    names = list((node.get("branches") or {}).keys())
    decided = _settle(str(node.get("settle") or ir.SETTLE_ALL), names, frame["results"], name)
    if decided is None:
        return
    frame["decided"] = True
    _cancel_children(r, iid, f"concurrent settled ({node.get('settle')})")
    _complete(r, iid, decided[0], decided[1])


def optional_choice(inst: Dict[str, Dict[str, Any]], chart, iid: str) -> bool:
    """Whether the choice instance ``iid`` is a door nobody has to take.

    A choice parked in a branch of a region that settles without that
    branch runs on by itself: :func:`_par_child_done` calls
    :func:`_cancel_children` the moment the settle is satisfied, so
    leaving the door alone changes nothing. ``improv-worker-v2``'s
    ``test-continue-gate`` -- a button racing the targeted-test loop under
    ``settle: race`` -- was the case this exists for (claunch-hbmhk; it was
    first ``test-skip-gate``, claunch-dsr4o, removed by claunch-az237.8.1, and
    went itself with claunch-az237.8.4): the rail used to draw it exactly like
    a gate the run was stopped on. The shape stays for any race of this kind.

    The nearest enclosing ``par`` answers it. ``race`` and ``any`` decide
    on the first branch, so every branch is skippable while there are two
    or more (with one branch they behave like ``all``). ``quorum:K``
    decides on K, so a branch is skippable while K is below the number of
    branches. ``all`` and ``allSettled`` need every branch. Everything
    this cannot prove -- no enclosing par, an unreadable node, a settle
    mode it does not know -- answers ``False``: a gate that really does
    stop the run must never be drawn as optional.

    Takes the run's instance map (``Run.inst``, or the ``inst`` document
    of a saved state) and its chart, so the daemon's rail asks the same
    question without building a :class:`Run` (``daemon/cflow2_web.py``
    ``rail_entry`` reads the saved state directly).
    """
    seen = set()
    cur = (inst.get(iid) or {}).get("parent")
    while cur is not None and cur not in seen:
        seen.add(cur)
        rec = inst.get(cur)
        if not rec:
            return False
        try:
            node = chart.node(rec.get("node"))
        except ir.IRError:
            return False
        if node.type == ir.T_CONCURRENT:
            names = list((node.get("branches") or {}).keys())
            if len(names) < 2:
                return False
            base, _, k = str(node.get("settle") or ir.SETTLE_ALL).partition(":")
            if base in (ir.SETTLE_RACE, ir.SETTLE_ANY):
                return True
            if base == ir.SETTLE_QUORUM:
                try:
                    return int(k or 1) < len(names)
                except (TypeError, ValueError):
                    return False
            return False
        cur = rec.get("parent")
    return False


def enclosing_deadline(inst: Dict[str, Dict[str, Any]], chart, iid: str) -> Optional[float]:
    """When the window a gate sits in closes: the nearest enclosing
    ``timeout`` still in its ``body`` phase.

    A person's gate carries no time of its own -- ``choose``'s
    ``timeout``/``otherwise`` is the routing group's clock, and an ask's
    ``deadline`` reads ``None`` once it falls to a person (``_ask_fall``).
    The five-minute window a card promises is the enclosing ``timeout``
    node's: :func:`_en_timeout` stamps ``frame["deadline"]`` and the time
    transition cancels the body when it passes (claunch-pgsuo case).
    Nothing carried that value to a card, so a gate that was about to
    vanish read as one that waits forever.

    Nested timeouts: the **earliest** deadline wins, because that is the
    window that fires first -- an inner timeout entered late can outlive
    the outer one. A timeout past its deadline, or one in ``else``, no
    longer bounds anything and the walk continues outward.

    Takes the instance map (``Run.inst``, or the ``inst`` document of a
    saved state) and the chart, as :func:`optional_choice` does, so the
    daemon's rail answers from the saved state.
    """
    seen = set()
    found: List[float] = []
    cur = (inst.get(iid) or {}).get("parent")
    while cur is not None and cur not in seen:
        seen.add(cur)
        rec = inst.get(cur)
        if not rec:
            break
        try:
            node = chart.node(rec.get("node"))
        except ir.IRError:
            break
        frame = rec.get("frame") or {}
        if node.type == ir.T_TIMEOUT and frame.get("phase") == "body":
            at = frame.get("deadline")
            if isinstance(at, (int, float)) and not isinstance(at, bool):
                found.append(float(at))
        cur = rec.get("parent")
    return min(found) if found else None


def _group_child_done(r: Run, iid: str, child: str, role: str, outcome: str, value: Any) -> None:
    frame = r.inst[iid]["frame"]
    if role == "do":
        frame["phase"] = "join"
        frame["do"] = {"outcome": outcome, "value": value}
        if outcome != ir.OUTCOME_OK:
            _cancel_children(r, iid, "group do failed")
            _complete(r, iid, outcome, value)
            return
    elif role == "member":
        frame["results"][child] = {"outcome": outcome, "value": value}
        frame["order"].append(child)
    _group_try_settle(r, iid)


def _group_counts_live(node: ir.Node) -> bool:
    """The group's ``limit`` counts its running members (claunch-z6uif)."""
    return node.get("limit_counts") == ir.LIMIT_COUNTS_LIVE


def group_counted(frame: Dict[str, Any], node: ir.Node) -> int:
    """How many members a group's ``limit`` sees now: every member forked
    (``limit_counts`` absent or ``all``), or only those without a result
    (``live``). A ``live`` group's frame may still hold finished members --
    a run whose definition gained the key, before :func:`_group_fold` --
    and they are not counted."""
    members = frame.get("members") or []
    if not _group_counts_live(node):
        return len(members)
    results = frame.get("results") or {}
    return sum(1 for m in members if m["instance"] not in results)


def _group_full(frame: Dict[str, Any], node: ir.Node) -> bool:
    limit = int(node.get("limit") or 0)
    return bool(limit) and group_counted(frame, node) >= limit


def _group_fold(r: Run, gid: str) -> None:
    """A ``live`` group keeps only its running members: each finished one
    leaves ``members``/``results``/``order`` for the frame's ``tally``, which
    is all :func:`_group_try_settle` needs, and the journal keeps its
    ``with`` and result (``group_member_done``). The finished calls it made
    leave ``calls`` with it (:func:`_prune_member_calls`). Folds every
    finished member at once, so a frame written before the group gained
    ``limit_counts: live`` is folded by its first fork or member end."""
    node = r.node_of(gid)
    if not _group_counts_live(node):
        return
    frame = r.inst[gid]["frame"]
    results = frame.get("results") or {}
    done = [m for m in frame.get("order") or [] if m in results]
    if not done:
        return
    tally = frame.setdefault("tally", {"count": 0, "ok": 0, "outcomes": {},
                                       "first": None, "first_bad": None})
    withs = {m["instance"]: m.get("with") for m in frame.get("members") or []}
    for m in done:
        res = results.pop(m)
        out = str(res.get("outcome"))
        tally["count"] += 1
        tally["outcomes"][out] = tally["outcomes"].get(out, 0) + 1
        if out == ir.OUTCOME_OK:
            tally["ok"] += 1
        elif tally["first_bad"] is None:
            tally["first_bad"] = out
        if tally["first"] is None:
            tally["first"] = out
        r.emit("group_member_done", node=node.id, instance=gid, member=m,
               args=withs.get(m), outcome=out, value=res.get("value"))
        _prune_member_calls(r, m)
    gone = set(done)
    frame["members"] = [m for m in frame.get("members") or [] if m["instance"] not in gone]
    frame["order"] = [m for m in frame.get("order") or [] if m not in gone]


def _tally_final(mode: str, tally: Dict[str, Any]) -> str:
    """:func:`_settle_final` read off a ``live`` group's tally (the members
    folded in finishing order)."""
    if not tally.get("count"):
        return ir.OUTCOME_OK
    base, _, k = (mode or ir.SETTLE_ALL_SETTLED).partition(":")
    if base == ir.SETTLE_ALL:
        return tally.get("first_bad") or ir.OUTCOME_OK
    if base == ir.SETTLE_RACE:
        return tally.get("first") or ir.OUTCOME_OK
    if base == ir.SETTLE_ANY:
        return ir.OUTCOME_OK if tally.get("ok") else ir.OUTCOME_FAIL
    if base == ir.SETTLE_QUORUM:
        return ir.OUTCOME_OK if int(tally.get("ok") or 0) >= int(k or 1) else ir.OUTCOME_FAIL
    return ir.OUTCOME_OK


def _group_try_settle(r: Run, iid: str) -> None:
    node = r.node_of(iid)
    _group_fold(r, iid)
    frame = r.inst[iid]["frame"]
    if frame.get("do") is None:
        return
    members = [m["instance"] for m in frame["members"]]
    if any(m not in frame["results"] for m in members):
        return
    settle = str(node.get("settle") or ir.SETTLE_ALL_SETTLED)
    if _group_counts_live(node):
        # folded above: every member that finished is in the tally
        tally = frame.get("tally") or {"count": 0, "ok": 0, "outcomes": {},
                                       "first": None, "first_bad": None}
        outcome = _tally_final(settle, tally)
        value = {"do": frame["do"]["value"], "members": [], "settled": tally}
        count = int(tally.get("count") or 0)
    else:
        outcome = _settle_final(settle, members, frame["results"], frame["order"])
        value = {
            "do": frame["do"]["value"],
            "members": [{"instance": m["instance"], "with": m["with"],
                         **frame["results"][m["instance"]]} for m in frame["members"]],
        }
        count = len(members)
    r.emit("group_settled", node=node.id, instance=iid, outcome=outcome,
           members=count, settle=settle)
    _complete(r, iid, outcome, value)


# ---------------------------------------------------------------------------
# finishing nodes (advance)


def _ensures(r: Run, iid: str, node: ir.Node, outcome: str, value: Any) -> Tuple[str, Any]:
    ens = (r.chart.spec or {}).get("ensures") or {}
    for key, text in ens.items():
        name, _, out = str(key).rpartition(".")
        if out != outcome or name not in (node.label, node.id):
            continue
        try:
            held = expr_mod.truthy(_eval(r, iid, text))
            error = None
        except expr_mod.ExprError as exc:
            held, error = False, str(exc)
        if not held:
            r.emit("monitor_violation", kind="ensures", key=key, node=node.id,
                   instance=iid, expr=text, error=error)
            reason = f"ensures {key} did not hold: {text}"
            return ir.OUTCOME_FAIL, {"reason": reason, "original": {"outcome": outcome,
                                                                    "value": value}}
    return outcome, value


def _complete(r: Run, iid: str, outcome: str, value: Any, handled: bool = False) -> None:
    """A node instance finished with ``(outcome, value)``: record, then advance."""
    if iid not in r.inst:
        return
    inst = r.inst[iid]
    node = r.chart.node(inst["node"])
    inst["await"] = None
    if node.type == ir.T_MUTEX:
        # the block's outcome is final: its key goes now, before an ``on``
        # handler of its own runs (docs 2.17.2)
        _resource_leave(r, iid)
    if node.type == ir.T_WAIT and node.get("seconds_pace"):
        _seconds_step_after(r, node, outcome)
    if not handled:
        # claunch-fnu6g D4: HEAD, branch and index against the entry snapshot.
        # Recorded and reported; the node's own outcome is left as it is.
        violation = _tree_guard_exit(r, iid, node)
        if violation and not r.deferred_error:
            r.deferred_error = violation
        key = node_key(node)
        r.state.setdefault("result", {})[key] = {"outcome": outcome, "value": value}
        own = value
        outcome, value = _ensures(r, iid, node, outcome, value)
        r.state["result"][key] = {"outcome": outcome, "value": value}
        _count_agent_landing_nudge(r, node, outcome, value)
        for sid in _result_scopes(r, inst.get("parent")):
            r.inst[sid].setdefault("results", {})[key] = {"outcome": outcome, "value": value}
        if node.bind and not (node.type == ir.T_INVOKE and node.get("async")):
            # the node's own value, before ensures (doc 4.2): the variable
            # keeps the shape the node returns. An async invoke's variable is
            # its callee's result, written when that arrives (2.17.1).
            r.state.setdefault("data", {})[node.bind] = own
            r.emit("bound", node=node.id, instance=iid, var=node.bind)
        # doc 4.5: the outcome is final -> do (at leave). A failing effect
        # turns it to 'fail', which the node's own 'on' handles like any other
        outcome, value = _leave_effects(r, iid, node, outcome, value)
        handler = node.on.get(outcome) if node.on else None
        if handler:
            inst["frame"]["on"] = outcome
            _enter_child(r, iid, handler, "on")
            return
    # doc 4.5: ... -> triggers (at leave) -> lifecycle.reset_at -> the parent
    _queue_triggers(r, iid, node, AT_LEAVE, outcome)
    _reset_at(r, node)
    r.emit("left", node=node.id, instance=iid, outcome=outcome)
    parent = inst.get("parent")
    role = inst.get("role")
    _forget(r, iid)
    if parent is None:
        _finish_run(r, outcome, value)
        return
    if parent in r.inst:
        _child_done(r, parent, iid, role or "", outcome, value)


def _child_done(r: Run, iid: str, child: str, role: str, outcome: str, value: Any) -> None:
    node = r.node_of(iid)
    frame = r.inst[iid]["frame"]
    if role == "on":
        _complete(r, iid, outcome, value, handled=True)
        return
    t = node.type
    if t == ir.T_SEQ:
        if outcome != ir.OUTCOME_OK:
            _complete(r, iid, outcome, value)
            return
        children = node.get("children") or []
        frame["idx"] += 1
        if frame["idx"] >= len(children):
            _complete(r, iid, ir.OUTCOME_OK, value)
            return
        env = {"prev": value} if node.get("pass_prev") else None
        _enter_child(r, iid, children[frame["idx"]], "seq", env)
    elif t in (ir.T_COND, ir.T_CHOOSE, ir.T_SCOPE):
        _complete(r, iid, outcome, value)
    elif t == ir.T_LOOP:
        _loop_child_done(r, iid, role, outcome, value)
    elif t == ir.T_CONCURRENT:
        _par_child_done(r, iid, role, outcome, value)
    elif t in (ir.T_TIMEOUT, ir.T_MUTEX):
        _complete(r, iid, outcome, value)
    elif t == ir.T_TRY:
        _try_child_done(r, iid, role, outcome, value)
    elif t == ir.T_GROUP:
        _group_child_done(r, iid, child, role, outcome, value)
    else:  # an atomic node never has children except an ``on`` handler
        _complete(r, iid, outcome, value)


def _try_child_done(r: Run, iid: str, role: str, outcome: str, value: Any) -> None:
    node = r.node_of(iid)
    frame = r.inst[iid]["frame"]
    catch = node.get("catch") or {}
    if role == "body":
        handler = None
        if outcome != ir.OUTCOME_OK:
            handler = catch.get(outcome) or catch.get("*")
        if handler:
            frame["phase"] = "catch"
            frame["caught"] = outcome
            _enter_child(r, iid, handler, "catch", {"prev": value})
            return
        _try_finally(r, iid, outcome, value)
        return
    if role == "catch":
        _try_finally(r, iid, outcome, value)
        return
    if role == "finally":
        pending = frame.get("pending") or {}
        sig = frame.get("signal")
        if outcome != ir.OUTCOME_OK:
            _complete(r, iid, outcome, value)
            return
        if sig:
            _propagate(r, iid, sig)
            return
        _complete(r, iid, pending.get("outcome", ir.OUTCOME_OK), pending.get("value"))


def _try_finally(r: Run, iid: str, outcome: str, value: Any) -> None:
    node = r.node_of(iid)
    frame = r.inst[iid]["frame"]
    if node.get("finally_child"):
        frame["phase"] = "finally"
        frame["pending"] = {"outcome": outcome, "value": value}
        _enter_child(r, iid, node.get("finally_child"), "finally")
        return
    _complete(r, iid, outcome, value)


# -- control signals -------------------------------------------------------


def _propagate(r: Run, start: str, sig: Dict[str, Any]) -> None:
    """Carry a control signal from instance ``start`` up to its target."""
    op = sig["op"]
    below = start
    cur = r.inst[start].get("parent") if start in r.inst else None
    while cur is not None and cur in r.inst:
        node = r.node_of(cur)
        frame = r.inst[cur]["frame"]
        if node.type == ir.T_LOOP and op in (ir.CTL_CONTINUE, ir.CTL_BREAK) \
                and (sig.get("target") in (None, node.id)):
            role = r.inst[below]["role"] if below in r.inst else ""
            if op == ir.CTL_BREAK:
                _cancel_children(r, cur, "break")
                frame["decided"] = True
                if node.get("mode") == ir.LOOP_RETRY:
                    vals = frame.get("last")
                elif node.get("parallel") and frame.get("results") is not None:
                    # a parallel foreach: the items that finished ok before
                    # the break, in item order
                    res = frame.get("results") or {}
                    vals = [res[k]["value"] for k in sorted(res, key=int)
                            if res[k].get("outcome") == ir.OUTCOME_OK]
                else:
                    vals = frame.get("values")
                _complete(r, cur, ir.OUTCOME_OK, vals)
                return
            if role.startswith("item:"):
                _drop(r, below, "continue")
                _loop_child_done(r, cur, role, ir.OUTCOME_OK, None)
                return
            _cancel_children(r, cur, "continue")
            if role == "between":
                _loop_pause(r, cur)
            elif node.get("mode") == ir.LOOP_RETRY:
                _loop_body_done(r, cur, "continue", None)
            else:
                _loop_body_done(r, cur, ir.OUTCOME_OK, None)
            return
        if node.type == ir.T_TRY and frame.get("phase") in ("body", "catch") \
                and node.get("finally_child"):
            _cancel_children(r, cur, op)
            frame["phase"] = "finally"
            frame["signal"] = sig
            _enter_child(r, cur, node.get("finally_child"), "finally")
            return
        if node.type == ir.T_SCOPE and op == ir.CTL_RETURN \
                and sig.get("target") in (None, node.id):
            _cancel_children(r, cur, "return")
            outcome = sig.get("outcome") or ir.OUTCOME_OK
            _complete(r, cur, outcome,
                      fill_optional(node.get("returns") or {}, outcome, sig.get("value")))
            return
        below = cur
        cur = r.inst[cur].get("parent")
    # nothing caught it: the run ends
    _drop(r, start, op)
    if op == ir.CTL_END:
        _finish_run(r, ir.OUTCOME_OK, None, how="end")
    elif op == ir.CTL_RETURN:
        outcome = sig.get("outcome") or ir.OUTCOME_OK
        _finish_run(r, outcome, fill_optional(r.chart.returns or {}, outcome, sig.get("value")),
                    how="return")
    else:
        _finish_run(r, ir.OUTCOME_FAIL, {"reason": f"{op} found no enclosing loop"})


# -- removal -----------------------------------------------------------------


def _forget(r: Run, iid: str) -> None:
    """Remove an instance with everything it held: its open delegation (a
    nested delegation run is aborted with the save), its hold, its open ask
    (responders that still had the question are told). Status and reason are
    recomputed from what holds remain."""
    r.inst.pop(iid, None)
    _release_holds(r, iid)


def _release_holds(r: Run, iid: str) -> None:
    """Cancel a frame's external work and approvals, retaining the frame itself."""
    for d in r.state.get("delegations", {}).values():
        if d.get("instance") == iid and d.get("status") in OPEN_DELEGATION + ("verifying",):
            d["status"] = "cancelled"
            d["finished"] = store_mod.utcnow()
            if d.get("nested"):
                r.nested_aborts.append(dict(d["nested"]))
    for c in r.state.get("calls", {}).values():
        if c.get("instance") == iid and c.get("status") == CALL_OPEN:
            _cancel_call(r, c, "the calling node or block was left")
    _resource_leave(r, iid)
    r.state["approvals"] = [a for a in r.state.get("approvals", []) if a.get("instance") != iid]
    for rec in (r.state.get("asks") or {}).values():
        if rec.get("instance") == iid and rec.get("status") == "open":
            rec["status"] = "cancelled"
            rec["closed"] = store_mod.utcnow()
            _withdraw(r, rec, "cancelled")
    _sync_waiting(r)


def _drop(r: Run, iid: str, why: str) -> None:
    """Cancel an instance and everything below it (journaled)."""
    for child in r.children_of(iid):
        _drop(r, child, why)
    if iid not in r.inst:
        return
    r.emit("left", node=r.inst[iid]["node"], instance=iid, outcome="cancelled", why=why)
    _forget(r, iid)


def _cancel_children(r: Run, iid: str, why: str) -> None:
    for child in r.children_of(iid):
        _drop(r, child, why)


def _finish_run(r: Run, outcome: str, value: Any, how: Optional[str] = None) -> None:
    for iid in list(r.inst):
        if iid in r.inst and r.inst[iid].get("parent") is None:
            _drop(r, iid, how or "run finished")
    declared = r.chart.returns or {}
    ok = outcome == ir.OUTCOME_OK or outcome in declared
    if ok and _acceptance_probes(r) and not (r.state.get("acceptance") or {}).get("passed"):
        _acceptance_begin(r, outcome, value, how)
        return
    _finish_final(r, outcome, value, how)


def _finish_final(r: Run, outcome: str, value: Any, how: Optional[str] = None) -> None:
    declared = r.chart.returns or {}
    ok = outcome == ir.OUTCOME_OK or outcome in declared
    r.state["approvals"] = [a for a in r.state.get("approvals") or []
                            if a.get("kind") != HOLD_ACCEPTANCE]
    r.state["status"] = ST_DONE if ok else ST_FAILED
    r.state["reason"] = None
    # instance holds went with their instances; a run-wide hold (a halt) is
    # kept on record -- progress is refused while it stands, so a run cannot
    # finish past one, and a person can still see and release it
    r.state["approvals"] = [a for a in r.state.get("approvals") or []
                            if a.get("instance") is None]
    r.state["outcome"] = outcome
    r.state["value"] = value
    r.state["finished"] = store_mod.utcnow()
    r.emit("done", outcome=outcome, value=value, how=how, status=r.state["status"])
    _reset_at(r, None)
    _request_round(r)


# -- recur (docs 2.1, recur) -----------------------------------------------------

#: Who filed a next-round request.
ROUND_BY_RECUR = "recur"
#: Seconds between a round's end and the auto start of the next (``recur.min_gap``).
RECUR_MIN_GAP_DEFAULT = ir.RECUR_MIN_GAP_DEFAULT


def _request_round(r: Run) -> None:
    """A recurring run that finished with outcome ``ok`` files its own next
    round; with ``auto`` the daemon's clock starts it (:func:`start_next_round`).
    A failed or aborted run files nothing (the loop stops where a person must
    look), and neither does a run ending with another declared outcome -- that
    is how a definition ends the loop itself (a leader's wind-down)."""
    recur = (r.chart.meta or {}).get("recur")
    if not recur or r.state.get("parent") or r.state.get("status") != ST_DONE \
            or r.state.get("outcome") != ir.OUTCOME_OK:
        return
    nxt = int(r.state.get("round") or 1) + 1
    gap = float(recur.get("min_gap", RECUR_MIN_GAP_DEFAULT))
    r.state["next_round"] = {"by": ROUND_BY_RECUR, "auto": bool(recur.get("auto")),
                             "round": nxt, "requested": store_mod.utcnow(),
                             "not_before": r.now + gap}
    r.emit("round_requested", round=nxt, auto=bool(recur.get("auto")), min_gap=gap)


def _next_round_chart(st: RunStore, state: Dict[str, Any]) -> Tuple[ir.Chart, bool]:
    """The definition the next round runs: reloaded by name (or by its
    generated path), so an updated definition takes effect at a round
    boundary; the snapshot when it cannot be loaded. ``(chart, reloaded)``."""
    cwd = str(st.cwd)
    refs = [str(state.get("workflow") or "")]
    source = str(state.get("source") or "")
    if source and source not in refs:
        refs.append(source)
    for ref in refs:
        if not ref:
            continue
        try:
            return load_definition(ref, cwd), True
        except Exception:  # noqa: BLE001 - try the next form, then the snapshot
            continue
    return st.load_chart(), False


def start_next_round(cwd: Optional[str] = None, scope: Optional[str] = None,
                     now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Start the slot's next round when its finished run filed an ``auto``
    request. Daemon-driven (the cflow2 clock). ``None`` when there is nothing
    to start: no request, a plain ``recur: true`` request (the driver starts
    that one), a live run in the slot, ``recur.min_gap`` seconds not yet past
    since the round ended, or a request cancelled meanwhile -- the start
    re-checks the request under the slot lock, so a cancel that lands while the
    next definition loads wins.

    The request is single use: the start archives the finished run, so a
    second call finds nothing."""
    st = RunStore(cwd, scope)
    if not st.exists():
        return None
    try:
        state = st.load_state()
    except StoreError:
        return None
    nxt = state.get("next_round") or {}
    if store_mod.recovery_held(state):
        return None
    if state.get("status") not in FINISHED_STATUSES or not nxt.get("auto"):
        return None
    t = time.time() if now is None else now
    if t < float(nxt.get("not_before") or 0):
        return None
    chart, reloaded = _next_round_chart(st, state)
    inputs = (state.get("data") or {}).get("inputs") if reloaded else None
    try:
        payload = start(chart, cwd=str(st.cwd), scope=st.scope, params=state.get("params"),
                        caps=state.get("caps"), now=now, driver=driver_of(state),
                        caller=CALLER_USER, inputs=inputs,
                        next_round_of=str(state.get("run_id") or ""))
    except FlowError:
        return None  # a start won the race, or the slot changed meanwhile
    note("round_auto_started", cwd=str(st.cwd), scope=st.scope, round=nxt.get("round"),
         previous=state.get("run_id"), reloaded=reloaded)
    if reloaded:
        # The slot now runs whatever the layers resolve NOW, so a definition
        # verdict measured against the previous round's snapshot is stale:
        # it would keep offering an update the run already has, and a press
        # would answer "already runs this definition" (claunch-wlk4s).
        # This is the ONLY place a definition is replaced outside a person's
        # press -- the ``rounds: true`` loop (`_loop_iterate`) keeps its chart
        # and so keeps its verdict valid. A fallback to the snapshot
        # (`reloaded` false) also keeps it. The import stays inside the
        # branch, the way this module's other daemon reaches do
        # (``run_probe`` just below): importing it at module scope would make
        # every ``cflow2`` user pay for a daemon module it never touches.
        try:
            from ..daemon import cflow2_definition

            cflow2_definition.forget(str(st.cwd), st.scope)
        except Exception:  # noqa: BLE001 - a stale verdict is not worth a start
            pass
    return {"workflow": payload.get("workflow"), "run": payload.get("run"),
            "round": nxt.get("round"), "driver": driver_of(state) or None,
            "previous": state.get("run_id")}


def cancel_next_round(reason: Optional[str] = None, *, cwd: Optional[str] = None,
                      scope: Optional[str] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """A person stops a recurring run: the pending next-round request is
    dropped (``round_cancelled``). The run itself is not touched."""
    def op(r: Run) -> None:
        if not r.state.get("next_round"):
            raise FlowError("no next round is requested in this slot")
        dropped = r.state.pop("next_round")
        r.emit("round_cancelled", round=dropped.get("round"), reason=reason, by=CALLER_USER)
    _mutate(cwd, scope, now, op)
    return status(cwd=cwd, scope=scope, now=now, tick=False)


# -- acceptance (typed start inputs, doc 2.6) ---------------------------------------

#: ``probe_runner`` for acceptance checks; ``None`` is :func:`default_probe_runner`.
ACCEPTANCE_RUNNER: Optional[ProbeRunner] = None


def _acceptance_probes(r: Run) -> List[Dict[str, Any]]:
    """The acceptance items with a probe (``spec.acceptance``, written by
    :func:`.inputs.apply`); text-only items are the agent's own check."""
    if r.state.get("parent"):
        return []  # a nested delegation run: the delegating run checks at its end
    items = (r.chart.spec or {}).get("acceptance") or []
    return [dict(i) for i in items if isinstance(i, dict) and i.get("probe")]


def _acceptance_begin(r: Run, outcome: str, value: Any, how: Optional[str]) -> None:
    """Hold an ``ok`` finish until the acceptance probes ran (outside the
    lock, in the background)."""
    token = secrets.token_hex(4)
    r.state["acceptance"] = {"status": "checking", "outcome": outcome, "value": value,
                             "how": how, "token": token, "checked_at": r.now, "failed": []}
    r.emit("acceptance_checking", items=[i.get("id") for i in _acceptance_probes(r)])
    st, now = r.store, r.now
    r.after.append(lambda: _launch(_acceptance_job, str(st.cwd), st.scope, token, now))


def _acceptance_job(cwd: str, scope: str, token: str, now: Optional[float]) -> None:
    st = RunStore(cwd, scope)
    try:
        snap = Run.load(st, now)
    except StoreError:
        return
    acc = snap.state.get("acceptance") or {}
    if acc.get("token") != token or snap.status not in LIVE_STATUSES:
        return
    runner = ACCEPTANCE_RUNNER or default_probe_runner
    results = []
    for item in _acceptance_probes(snap):
        verdict, output, code = _probe_verdict(_run_probe(snap, None, runner, item["probe"]))
        results.append({"id": item.get("id"), "text": item.get("text"), "probe": item["probe"],
                        "met": verdict == PROBE_HOLDS, "exit": code,
                        "output": _tail(str(output or ""))[-1000:]})

    def op(r: Run) -> None:
        acc = r.state.get("acceptance") or {}
        if acc.get("token") != token or r.status not in LIVE_STATUSES:
            return
        failed = [x for x in results if not x["met"]]
        acc["checked_at"] = r.now
        if not failed:
            acc.update(status="passed", passed=True, failed=[])
            r.emit("acceptance_passed", items=[x["id"] for x in results])
            _finish_final(r, acc["outcome"], acc.get("value"), acc.get("how"))
            return
        acc.update(status="failed", failed=failed)
        r.state["approvals"] = [a for a in r.state.get("approvals") or []
                                if a.get("kind") != HOLD_ACCEPTANCE]
        r.state["approvals"].append({"kind": HOLD_ACCEPTANCE, "instance": None,
                                     "failed": [x["id"] for x in failed],
                                     "opened_at": r.now})
        r.emit("acceptance_failed", failed=[{k: x[k] for k in ("id", "text", "exit")}
                                            for x in failed])
    try:
        _mutate(cwd, scope, now, op)
    except (FlowError, StoreError):
        pass


def _acceptance_recheck_due(r: Run) -> Optional[str]:
    acc = r.state.get("acceptance") or {}
    if acc.get("status") != "failed" or r.status not in LIVE_STATUSES:
        return None
    if r.now - float(acc.get("checked_at") or 0) < ACCEPTANCE_RECHECK:
        return None
    return acc.get("token")


def accept_anyway(reason: Optional[str] = None, *, by: str = CALLER_USER,
                  cwd: Optional[str] = None, scope: Optional[str] = None,
                  now: Optional[float] = None) -> Dict[str, Any]:
    """A person accepts a finish whose acceptance probes failed: the run
    finishes with the outcome it reached (``acceptance_waived``)."""
    def op(r: Run) -> None:
        _require_progress(r)
        acc = r.state.get("acceptance") or {}
        if acc.get("status") != "failed":
            raise FlowError("no failed acceptance check holds this run")
        acc.update(status="waived", passed=True)
        r.emit("acceptance_waived", by=by, reason=reason,
               failed=[x.get("id") for x in acc.get("failed") or []])
        _finish_final(r, acc["outcome"], acc.get("value"), acc.get("how"))
    _mutate(cwd, scope, now, op)
    return status(cwd=cwd, scope=scope, now=now, tick=False)


# ---------------------------------------------------------------------------
# delegation


VIA_INTERNAL = "internal"
VIA_MCP = "mcp"
VIA_NESTED = "nested"


def _subtree(chart: ir.Chart, node_id: str) -> List[ir.Node]:
    """The nodes a delegation of ``node_id`` runs (without the node's own
    ``on`` handlers, which run in the delegating run)."""
    return list(ir.subtree_nodes(chart, node_id))


def _subtree_flat(chart: ir.Chart, node_id: str) -> bool:
    """Only task/seq nodes, no ``on``/``bind``/``ensures`` below the root
    (``ir.subtree_is_flat``)."""
    return bool(ir.subtree_is_flat(chart, node_id))


def _user_gates(chart: ir.Chart, node_id: str) -> List[str]:
    """A person's gates inside a subtree: a ``chooser: user`` choice, a task
    with ``ask``. A delegate has no person to put them to."""
    out = []
    for n in _subtree(chart, node_id):
        if n.type == ir.T_CHOOSE and ir.CHOOSER_USER in ir.chooser_set(n):
            out.append(f"choose {n.label or n.id} (chooser: user)")
        elif n.type == ir.T_TASK and n.get("ask"):
            out.append(f"task {n.label or n.id} (ask)")
    return out


def _plan(node: ir.Node, caps: Any, flat: bool) -> Any:
    return caps_mod.plan_node(node, caps, flat=flat)


def _next_undispatched(node: ir.Node, current: str, caps: Any, flat: bool) -> str:
    return executors.InlineFallback.next_executor(node, current, caps, flat=flat)


def _delegate(r: Run, iid: str) -> bool:
    """Enter a delegation point. True when the subtree is NOT expanded here.

    A subtree with a person's gate in it (``chooser: user``, ``ask``) is never
    delegated: it runs inline (``fallback``; the static check reports it as an
    error). A flat subtree (task/seq only) goes out as one brief and comes
    back as one result. Any other subtree, for a ``subagent`` or ``session``
    executor, becomes a nested delegation run the delegate drives with the
    flow_* tools (doc 7)."""
    node = r.node_of(iid)
    if caps_mod is None:
        r.emit("fallback", node=node.id, cause="caps module unavailable", route="inline")
        return False
    gates = _user_gates(r.chart, node.id)
    if gates:
        r.emit("fallback", node=node.id, instance=iid, decision="executor",
               cause="a person's gate inside the delegated subtree: " + ", ".join(gates),
               route=f"{', '.join(node.executor)} -> inline")
        return False
    flat = _subtree_flat(r.chart, node.id)
    caps = r.caps
    plan = _plan(node, caps, flat)
    for ex, cap in plan.executor.skipped:
        r.emit("fallback", node=node.id, instance=iid, cause=cap,
               route=f"{ex} -> next preference", decision="executor")
    for part_name in ("returns", "readonly", "parallel", "budget", "carry"):
        part = getattr(plan, part_name, None)
        if part is not None and part.degraded:
            r.emit("fallback", node=node.id, instance=iid,
                   cause=part.capability or "; ".join(part.degraded),
                   route=part.route, decision=part_name, detail=list(part.degraded))
    executor = plan.route
    if executor in executors.DISPATCHED and not executors.available(str(r.store.cwd)):
        nxt = _next_undispatched(node, executor, caps, flat)
        r.emit("fallback", node=node.id, instance=iid,
               cause=f"no {executor} dispatcher available (no daemon clock watching "
                     f"this directory)",
               route=f"{executor} -> {nxt}", decision="executor")
        executor = nxt
        if executor != plan.route:
            plan = _plan(_with_executor(node, executor), caps, flat)
    if executor == ir.EXEC_INLINE:
        return False

    dels = r.state.setdefault("delegations", {})
    did = f"d{len(dels) + 1}"
    rec: Dict[str, Any] = {
        "id": did, "instance": iid, "node": node.id, "label": shown_label(r.chart, node),
        "executor": executor, "status": "pending" if executor == ir.EXEC_SUBAGENT else "queued",
        "route": plan.to_dict(), "receipt": None, "started": store_mod.utcnow(),
        "started_at": r.now, "finished": None, "attempts": 0, "errors": [],
        "returns": returns_of(node), "flat": flat,
    }
    dels[did] = rec
    r.inst[iid]["await"] = AW_DELEGATION
    r.inst[iid]["frame"]["delegation"] = did
    r.emit("delegate_started", node=node.id, instance=iid, delegation=did,
           executor=executor, route=plan.route, nested=None if flat else True)
    if not flat:
        _open_nested(r, iid, rec)
        if rec["status"] not in OPEN_DELEGATION:
            return True  # the nested run finished on entry; already applied
    if executor in executors.DISPATCHED:
        executors.dispatch(rec, r)
    return True


def _with_executor(node: ir.Node, executor: str) -> ir.Node:
    clone = ir.Node.from_dict(node.to_dict())
    clone.executor = [executor]
    return clone


# -- nested delegation runs ----------------------------------------------------


def nested_scope(scope: str, did: str) -> str:
    return f"{scope}{store_mod.NESTED_SEP}{did}"


def _nested_chart(r: Run, node: ir.Node) -> ir.Chart:
    """The delegation node's subtree as a chart of its own: the root keeps
    its body but not its executor, ``on``, ``bind`` or ensures (the
    delegating run applies those when the result comes back). Nor does it
    keep the root's ``do:`` and ``triggers`` (the delegating run applies them
    when it enters and leaves the node, doc 2.7/2.8) or the collections:
    they live in the delegating run only."""
    nodes: Dict[str, ir.Node] = {}
    for n in _subtree(r.chart, node.id):
        nodes[n.id] = ir.Node.from_dict(n.to_dict())
    root = nodes[node.id]
    root.parent = None
    root.executor = []
    root.on = {}
    root.bind = None
    root.props.pop("do", None)
    root.props.pop("triggers", None)
    labels = {x for n in nodes.values() if n.id != node.id for x in (n.id, n.label) if x}
    spec = json.loads(json.dumps(r.chart.spec or {}))
    spec.pop("monitors", None)  # run-wide: the delegating run watches them
    spec["ensures"] = {k: v for k, v in (spec.get("ensures") or {}).items()
                       if str(k).rsplit(".", 1)[0] in labels}
    return ir.Chart(
        name=f"{r.chart.name}~{node.label or node.id}", nodes=nodes, root=node.id,
        kind=ir.KIND_WORKFLOW, description=f"nested delegation run of {node.label or node.id}",
        meta={k: v for k, v in (r.chart.meta or {}).items() if k != "collections"},
        params={}, returns=returns_of(node), data={},
        rules=dict(r.chart.rules or {}), spec=spec, source=r.chart.source,
    )


def _open_nested(r: Run, iid: str, rec: Dict[str, Any]) -> None:
    """Start the nested run of a delegation whose subtree is not flat, in the
    same directory under scope ``<scope>~<delegation id>``, with the
    delegation's params and a snapshot of the run data. Its driver is the
    delegate: the delegating run's driver for ``subagent`` (a sub-agent calls
    the tools from the driver's session), the assigned child session for
    ``session``."""
    node = r.node_of(iid)
    scope = nested_scope(r.store.scope, rec["id"])
    link = {"cwd": str(r.store.cwd), "scope": r.store.scope, "delegation": rec["id"],
            "run": r.state.get("run_id"), **_link_holders(r, iid)}
    rec["nested"] = {"cwd": str(r.store.cwd), "scope": scope}
    chart = _nested_chart(r, node)
    params = json.loads(json.dumps(r.env(iid).get("params") or {}, default=str))
    data = json.loads(json.dumps(r.state.get("data") or {}, default=str))
    st = RunStore(str(r.store.cwd), scope)
    driver = driver_of(r.state) if rec["executor"] == ir.EXEC_SUBAGENT else ""
    # a nested run is created here: this lock is one of the two that may
    # bring a slot into being (claunch-q5pmp)
    with st.lock(create=True):
        if st.exists():
            _abort_nested({"cwd": str(st.cwd), "scope": scope}, locked=True)
            st.archive()
        elif st.chart_path.exists():
            st.chart_path.unlink()
        child = _new_run(st, chart, params=params, data=data, caps=r.state.get("caps"),
                         driver=driver, now=r.now, parent=link)
        done = child.state.get("status") in FINISHED_STATUSES
        if done:
            child.state["delivered"] = True  # applied below, in this lock
        child.save()
        child.after = []  # nothing of the child's may wait on this run's lock
        outcome, value = child.state.get("outcome"), child.state.get("value")
    r.emit("nested_started", delegation=rec["id"], node=node.id, instance=iid, scope=scope)
    if done:
        _nested_result(r, rec, child.state.get("status"), outcome, value)


def _abort_nested(link: Dict[str, Any], locked: bool = False, _depth: int = 0) -> None:
    """Abort a nested run (its delegation or call was cancelled) and, below
    it, the nested runs it had open itself. Marked delivered: nothing goes
    back to the parent."""
    below: List[Dict[str, Any]] = []
    try:
        st = RunStore(link["cwd"], link["scope"])
        if not st.exists():
            return

        def go() -> None:
            child = Run.load(st)
            if child.status in LIVE_STATUSES:
                _abort(child, "its delegation or call was cancelled in the parent run")
            child.state["delivered"] = True
            # a mutex the callee run held goes with it (docs 2.17.2)
            _apply_resource_releases(child)
            child.store.commit(child.state, child.events)
            below.extend(child.nested_aborts)

        if locked:
            go()
        else:
            with st.lock():
                go()
    except (StoreError, OSError, KeyError):
        pass
    if _depth < 16:
        for sub in below:
            _abort_nested(sub, _depth=_depth + 1)


def _nested_result(r: Run, rec: Dict[str, Any], status_: Optional[str], outcome: Any,
                   value: Any) -> None:
    """A nested run finished: its root outcome/value is the delegation's
    result, validated against ``returns`` like any submission."""
    if rec["status"] not in OPEN_DELEGATION:
        return
    if status_ == ST_ABORTED:
        _fail_delegation(r, rec, "the nested delegation run was aborted")
        return
    outcome = str(outcome or ir.OUTCOME_FAIL)
    rec["attempts"] = int(rec.get("attempts") or 0) + 1
    errors = validate_result(rec.get("returns") or {ir.OUTCOME_OK: {}}, outcome, value)
    if errors:
        # the nested run cannot be re-run: an invalid result fails at once
        rec["attempts"] = max(int(rec["attempts"]), 2)
        _reject(r, rec, errors)
        return
    _accept(r, rec, outcome, value, f"nested run {rec['nested']['scope']}")


def deliver_nested(cwd: str, scope: str) -> bool:
    """Hand a finished nested run's result to its delegating run (called
    after the nested run's lock is released, and by the parent's status
    reconcile). True when something was delivered."""
    st = RunStore(cwd, scope)
    try:
        state = st.load_state()
    except StoreError:
        return False
    link = state.get("parent")
    if not link or state.get("delivered") or state.get("status") not in FINISHED_STATUSES:
        return False

    def op(r: Run) -> None:
        if link.get("call"):
            rec = (r.state.get("calls") or {}).get(link["call"])
        else:
            rec = (r.state.get("delegations") or {}).get(link.get("delegation"))
        if r.status not in LIVE_STATUSES or rec is None \
                or (rec.get("nested") or {}).get("scope") != scope:
            return
        if link.get("call"):
            _call_result(r, rec, state.get("status"), state.get("outcome"), state.get("value"))
            return
        _nested_result(r, rec, state.get("status"), state.get("outcome"), state.get("value"))
    try:
        _mutate(link["cwd"], link["scope"], None, op)
    except (FlowError, StoreError):
        return False
    with st.lock():
        cur = st.load_state()
        cur["delivered"] = True
        st.save_state(cur)
    return True


def _reconcile_nested(st: RunStore) -> None:
    """Deliver results of nested runs that finished without handing them on
    (the process finishing them went away first)."""
    try:
        state = st.load_state()
    except StoreError:
        return
    for rec in (state.get("delegations") or {}).values():
        nested = rec.get("nested")
        if nested and rec.get("status") in OPEN_DELEGATION:
            deliver_nested(nested["cwd"], nested["scope"])
    for rec in (state.get("calls") or {}).values():
        if rec.get("status") == CALL_OPEN:
            deliver_nested(rec["nested"]["cwd"], rec["nested"]["scope"])


# -- accepting a delegation result ----------------------------------------------


def _accept(r: Run, rec: Dict[str, Any], outcome: str, value: Any, source: str) -> None:
    """Apply a valid delegation result. While a monitor halts the run the
    result is kept (``held``) and applied when a person resumes it."""
    did = rec["id"]
    if _halted(r):
        rec["held"] = {"outcome": outcome, "value": value, "source": source}
        r.emit("delegate_held", delegation=did, node=rec["node"], outcome=outcome,
               reason="the run is halted by a monitor; applied on resume")
        return
    receipt = r.store.write_receipt(did, {
        "delegation": did, "node": rec["node"], "outcome": outcome,
        "value": value, "source": source, "submitted": store_mod.utcnow(),
    })
    rec.pop("held", None)
    rec.update({"status": "returned", "receipt": str(receipt),
                "finished": store_mod.utcnow(), "outcome": outcome})
    r.emit("delegate_returned", delegation=did, node=rec["node"],
           outcome=outcome, receipt=str(receipt))
    _complete(r, rec["instance"], outcome, value)


def _fail_delegation(r: Run, rec: Dict[str, Any], reason: str,
                     outcome: str = ir.OUTCOME_FAIL) -> None:
    rec["status"] = "timeout" if outcome == ir.OUTCOME_TIMEOUT else "failed"
    rec["finished"] = store_mod.utcnow()
    rec.setdefault("errors", []).append([reason])
    r.emit("delegate_failed", delegation=rec["id"], node=rec["node"], reason=reason,
           outcome=outcome)
    _complete(r, rec["instance"], outcome, {"reason": reason})


def _delegation_verifies(r: Run, rec: Dict[str, Any]) -> List[ir.Node]:
    """Tasks of a flat delegated subtree that declare ``verify``."""
    return [n for n in _subtree(r.chart, rec["node"])
            if n.type == ir.T_TASK and verify_spec(n)]


def brief(r: Run, did: str) -> Dict[str, Any]:
    """What a delegate gets: rendered prompts of the subtree's tasks in order,
    the return schema, the rules, the route plan -- and, for a subtree with
    control structure, the nested run it drives.

    A task of the subtree that has already entered reads the definition text
    it entered under (:func:`_subtree_srcs`, claunch-kivuk): a definition
    replaced while the delegation is open must not reword a task already under
    way, which is the rule every other prompt path follows (claunch-f1og0).
    A task not yet entered reads the definition as it stands now -- the point
    of the replacement is that it reaches what has not started."""
    rec = r.state["delegations"][did]
    iid = rec["instance"]
    node = r.chart.node(rec["node"])
    env = r.env(iid) if iid in r.inst else r.env(None)
    srcs = _subtree_srcs(r, iid if iid in r.inst else None)
    tasks = []
    rule_ids: List[str] = []
    rule_bodies: Dict[str, Dict[str, Any]] = {}
    for n in _subtree(r.chart, node.id):
        if n.type != ir.T_TASK:
            continue
        src = srcs.get(n.id)
        tasks.append({
            "node": n.id, "label": n.label or None, "title": n.get("title"),
            "prompt": node_prompt(r, n, env, src), "done_when": n.get("done_when"),
            "verify": n.get("verify"), "returns": returns_of(n),
            "effects": n.get("effects") or [],
        })
        frozen = _src_rules(src) if src is not None else None
        for rid in _rule_ids(n, src):
            if rid not in rule_ids:
                rule_ids.append(rid)
            if frozen and rid in frozen and rid not in rule_bodies:
                # the body the task's own prompt was rendered from
                rule_bodies[rid] = frozen[rid]
    rules = []
    for rid in rule_ids:
        body = rule_bodies.get(rid) or r.chart.rules.get(rid) or {}
        if not rule_active(body, env):
            continue
        rules.append({"id": rid, "text": body.get("text")})
    receipt = str(r.store.receipt_path(did))
    out = {
        "delegation": did, "node": node.id, "label": shown_label(r.chart, node),
        "type": node.type, "executor": rec["executor"], "status": rec["status"],
        "with": env.get("params") if node.type == ir.T_SCOPE else None,
        "tasks": tasks, "returns": rec.get("returns") or returns_of(node),
        "rules": rules, "route": rec.get("route"),
        "receipt_path": receipt,
    }
    nested = rec.get("nested")
    if nested:
        out["nested"] = dict(nested)
        out["tasks_outline_only"] = True
        out["submit"] = (
            f"this subtree has control structure, so the engine drives it as a nested run "
            f"in {nested['cwd']} under scope {nested['scope']!r}. Drive it like any run, "
            f"passing scope={nested['scope']!r} (and cwd={nested['cwd']!r} when you stand "
            f"in another directory) to every flow_* call: flow_status for what is active, "
            f"flow_report for each task, flow_select for each choice, until it is done. "
            f"Its final outcome and value become this delegation's result on their own -- "
            f"do not submit with flow_delegate. The task list above is an outline; the "
            f"nested run's flow_status is what to follow."
        )
    else:
        verifies = [t["label"] or t["node"] for t in tasks if t.get("verify")]
        out["submit"] = (
            "run the tasks above in order in a fresh context, then submit ONE result "
            "for the whole delegation with flow_delegate(delegation, outcome, value) "
            "matching 'returns'. Without MCP access the delegate writes "
            f'{{"outcome": ..., "value": {{...}}}} to {receipt} and the driver '
            "submits that path as receipt_path."
            + (f" An ok result is accepted only after the verify of "
               f"{', '.join(verifies)} passes (the engine runs it)." if verifies else "")
        )
    return out


# ---------------------------------------------------------------------------
# public operations


def _mutate(cwd: Optional[str], scope: Optional[str], now: Optional[float],
            fn: Callable[[Run], Any], lock_timeout: Optional[float] = None) -> Any:
    """Load, apply ``fn`` under the run lock, save. Time-based moves that are
    due (an ask's deadline, a timeout, a wait's seconds) apply first, so an
    operation never lands on a state the clock has already moved past."""
    st = RunStore(cwd, scope)
    with (st.lock() if lock_timeout is None else st.lock(lock_timeout)):
        r = Run.load(st, now)
        moved = _tick_time(r) if r.status in LIVE_STATUSES else 0
        out = fn(r)  # a refusal raises before save: nothing is written
        if r.status in LIVE_STATUSES:
            _tick_until(r)  # a change may have made a 'wait: until' hold
        _note_time_moves(r, moved)
        r.save()
    r.run_after()
    if r.deferred_error:
        raise FlowError(r.deferred_error)
    return out


def _require_live(r: Run) -> None:
    if r.status not in LIVE_STATUSES:
        raise FlowError(
            f"run {r.state.get('run_id')} is {r.status}; start a new one with flow_start"
        )


def _require_progress(r: Run) -> None:
    """Live and not halted: a halting monitor stops every move of the run."""
    _require_live(r)
    halted = _halted(r)
    if halted:
        raise FlowError(
            f"run {r.state.get('run_id')} is halted by monitor {', '.join(halted)}: nothing "
            f"moves until a person resumes it ('claunch cflow2 resume' or the web UI). Tell "
            f"the user what the monitor found; do not work around it")


def _absent(value: Any) -> bool:
    return value is None


def _validate_params(chart: ir.Chart, params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    params = dict(params or {})
    decls = chart.params or {}
    if decls:
        unknown = sorted(set(params) - set(decls))
        if unknown:
            raise FlowError(f"unknown params {', '.join(unknown)} (declared: {', '.join(decls)})")
    out: Dict[str, Any] = {}
    for name, decl in decls.items():
        decl = decl or {}
        if not _absent(params.get(name)):
            out[name] = params[name]
        elif "default" in decl:
            out[name] = json.loads(json.dumps(decl["default"]))
        elif decl.get("required"):
            raise FlowError(f"missing required param {name!r} (null is no value)")
        else:
            out[name] = None
    for name, value in params.items():
        out.setdefault(name, value)
    return out


# -- values in shell commands (verify) -------------------------------------------

#: The only value references a ``verify`` command string may hold: a param or a
#: top-level data name. Each becomes a reference to an environment variable
#: (``CFLOW_IN_<NAME>`` / ``CFLOW_DATA_<NAME>``); the value itself never
#: becomes shell text.
_SHELL_REF = re.compile(r"^\$?(params|data)\.([A-Za-z_][A-Za-z0-9_-]*)$")


def _data_env_name(name: str) -> str:
    return "CFLOW_DATA_" + re.sub(r"[^A-Za-z0-9]", "_", str(name)).upper()


#: Root names of the run's expression environment; ``${name...}`` with one of
#: these (or with a ``.``/``[`` path) is a cflow value reference. Anything
#: else -- ``${HOME}``, ``${CFLOW_IN_X}``, ``${VAR:-x}`` -- is the shell's own.
_VALUE_ROOTS = ("params", "data", "prev", "item", "result", "visits", "caps", "probe",
                "inputs", "col", "session")


def _is_value_ref(inner: str) -> bool:
    inner = inner.strip()
    if not inner or inner.startswith("frag:"):
        return False
    if inner.startswith("$"):
        return True
    m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)(.*)$", inner, re.S)
    if not m:
        return False
    root, rest = m.group(1), m.group(2)
    return root in _VALUE_ROOTS or rest[:1] in (".", "[")


def _shell_refs(text: str) -> List[Tuple[int, int, str]]:
    """``(start, end, quoting)`` of every cflow value reference in ``text``
    where quoting is ``none``/``double``/``single`` -- the shell quoting
    state the reference sits in. Shell parameter expansions are not
    references (:func:`_is_value_ref`)."""
    out: List[Tuple[int, int, str]] = []
    state = "none"
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "$" and text.startswith("${", i):
            end = text.find("}", i + 2)
            if end != -1:
                if _is_value_ref(text[i + 2:end]):
                    out.append((i, end + 1, state))
                i = end + 1
                continue
        if state == "single":
            if ch == "'":
                state = "none"
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'" and state == "none":
            state = "single"
        elif ch == '"':
            state = "double" if state == "none" else "none"
        i += 1
    return out


def shell_ref_problems(text: Any, what: str) -> List[str]:
    """Why ``text`` (a shell command) cannot be run with its value references
    turned into environment variables; empty when it can."""
    if isinstance(text, (list, tuple)):
        return [f"{what}: value reference in argv item {x!r} -- read the value from the "
                f"environment (CFLOW_IN_NAME / CFLOW_DATA_NAME) instead"
                for x in text if "${" in str(x)]
    if not isinstance(text, str):
        return []
    problems = []
    for a, b, quoting in _shell_refs(text):
        ref = text[a + 2:b - 1].strip()
        if not _SHELL_REF.match(ref):
            problems.append(f"{what}: value reference ${{{ref}}} -- a shell command may only "
                            f"name ${{params.NAME}} or ${{data.NAME}} (passed as environment "
                            f"variables CFLOW_IN_NAME / CFLOW_DATA_NAME)")
        elif quoting == "single":
            problems.append(f"{what}: ${{{ref}}} sits inside single quotes, where the shell "
                            f"does not expand the variable it becomes")
    return problems


def _shell_command(text: str) -> str:
    """``text`` with each ``${params.X}``/``${data.X}`` replaced by a quoted
    reference to its environment variable (``"${CFLOW_IN_X}"``, bare inside
    double quotes). Callers checked :func:`shell_ref_problems` first."""
    out, last = [], 0
    for a, b, quoting in _shell_refs(text):
        m = _SHELL_REF.match(text[a + 2:b - 1].strip())
        if not m:
            raise FlowError(f"verify {text!r}: unsupported value reference "
                            f"{text[a:b]!r}")
        var = _env_name(m.group(2)) if m.group(1) == "params" else _data_env_name(m.group(2))
        out.append(text[last:a])
        out.append(f"${{{var}}}" if quoting == "double" else f'"${{{var}}}"')
        last = b
    out.append(text[last:])
    return "".join(out)


def check_shell_refs(chart: ir.Chart) -> List[str]:
    """Every ``verify`` string and every probe (wait and monitor) of ``chart``
    checked against the shell value rule (probes follow the same rule:
    ``${params.X}``/``${data.X}`` become environment variable references)."""
    problems: List[str] = []
    for n in chart.nodes.values():
        if n.type == ir.T_TASK:
            spec = verify_spec(n)
            if spec:
                problems += shell_ref_problems(spec["run"], f"task {n.label or n.id} verify")
            for plat in ("windows", "linux"):
                cmd = (n.get("restart") or {}).get(plat)
                if cmd:
                    problems += shell_ref_problems(cmd, f"task {n.label or n.id} restart.{plat}")
        if n.type == ir.T_WAIT:
            problems += shell_ref_problems(n.get("probe"), f"wait {n.label or n.id} probe")
            for c in n.get("checks") or []:
                problems += shell_ref_problems(c.get("probe"),
                                               f"wait {n.label or n.id} check {c.get('id')}")
    for name, body in ((chart.spec or {}).get("monitors") or {}).items():
        for pname, cmd in _monitor_probes(dict(body or {}), str(name)).items():
            problems += shell_ref_problems(cmd, f"monitor {name} probe {pname}")
    return problems


# -- starting ----------------------------------------------------------------------


#: The state key (and status field) of the start's free-text context
#: (:func:`start`, claunch-s9f1t).
CONTEXT_KEY = "context"


#: The state key of the run's number among all the runs of its slot, whatever
#: workflow each ran (claunch-m2fcu): shown as ``run #N`` before everything
#: else in a run's status. ``round`` counts a run's own rounds and stays as is.
SESSION_RUN_KEY = "session_run"


def session_run_number(st: RunStore) -> int:
    """The number the slot's next run takes: the archived runs, whatever their
    workflow, plus this one. A finished run leaves the slot for the archive
    before the next one starts (:func:`start`), so the count is complete."""
    return len(st.archived()) + 1


def _new_run_state(st: RunStore, chart: ir.Chart, *, params: Dict[str, Any], data: Any,
                   caps: Any, driver: str, now: Optional[float],
                   parent: Optional[Dict[str, Any]] = None,
                   previous: Optional[Dict[str, Any]] = None,
                   side: Optional[Dict[str, Any]] = None,
                   mesh: Optional[str] = None,
                   driver_parent: str = "",
                   context: Optional[str] = None) -> Tuple[str, Dict[str, Any]]:
    """The run's id and initial state — :func:`_new_run` up to the snapshot.

    Split out so the snapshot is written between building the state and
    finishing the run (claunch-5jwx2). Everything here is in-memory."""
    run_id = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now if now is not None else None)) \
        + "-" + uuid.uuid4().hex[:6]
    state: Dict[str, Any] = {
        "version": 1, "run_id": run_id, "workflow": chart.name, "source": chart.source,
        "status": ST_RUNNING, "reason": None, "started": store_mod.utcnow(),
        "updated": None, "finished": None, "params": params,
        "data": json.loads(json.dumps(data or {})), "result": {}, "visits": {},
        "inst": {}, "active": [], "delegations": {}, "approvals": [], "seq": 0,
        "caps": caps if isinstance(caps, dict) or caps is None else _caps_to_json(caps),
        "probe": {}, "outcome": None, "value": None,
        "scope": st.scope, "cwd": str(st.cwd), "driver": driver or "",
        "mesh": str(mesh or "").strip(),
        DRIVER_PARENT: str(driver_parent or "").strip(),
        store_mod.DAEMON_KEY: store_mod.daemon_of(st.scope),
    }
    if str(context or "").strip():
        state[CONTEXT_KEY] = str(context).strip()
    if parent:
        state["parent"] = parent
    else:
        # rounds and choice windows belong to the slot (docs 2.1 recur, 2.3
        # interval): ``previous`` is the slot's last run of this definition
        prev = previous or {}
        state["round"] = int(prev.get("round") or 1) + 1 if prev.get("next_round") else 1
        state[SESSION_RUN_KEY] = session_run_number(st)
        if prev.get("windows"):
            state["windows"] = dict(prev["windows"])
    if side:
        state["side"] = side
    return run_id, state


def _new_run_finish(st: RunStore, chart: ir.Chart, run_id: str, state: Dict[str, Any],
                    *, params: Dict[str, Any], driver: str, now: Optional[float],
                    parent: Optional[Dict[str, Any]] = None,
                    inputs: Optional[Dict[str, Any]] = None,
                    previous: Optional[Dict[str, Any]] = None,
                    side: Optional[Dict[str, Any]] = None,
                    mesh: Optional[str] = None) -> Run:
    """The Run object and root entry for the state :func:`_new_run_state` built
    (lock held, snapshot already written). The caller saves."""
    r = Run(st, chart, state, now)
    r.emit("started", run=run_id, workflow=chart.name, source=chart.source or None,
           params=params, driver=driver or None, parent=parent, inputs=inputs, side=side,
           mesh=str(mesh or "").strip() or None,
           context=state.get(CONTEXT_KEY) or None)
    _init_collections(r, previous)
    _enter(r, chart.root, None, "root")
    _tick_time(r)
    return r


def _new_run(st: RunStore, chart: ir.Chart, *, params: Dict[str, Any], data: Any,
             caps: Any, driver: str, now: Optional[float],
             parent: Optional[Dict[str, Any]] = None,
             inputs: Optional[Dict[str, Any]] = None,
             previous: Optional[Dict[str, Any]] = None,
             side: Optional[Dict[str, Any]] = None,
             mesh: Optional[str] = None,
             driver_parent: str = "",
             context: Optional[str] = None) -> Run:
    """A fresh run in ``st`` (lock held, slot empty): snapshot, state, root
    entered. The caller saves."""
    run_id, state = _new_run_state(
        st, chart, params=params, data=data, caps=caps, driver=driver, now=now,
        parent=parent, previous=previous, side=side, mesh=mesh,
        driver_parent=driver_parent, context=context)
    st.write_chart(chart)
    return _new_run_finish(
        st, chart, run_id, state, params=params, driver=driver, now=now, parent=parent,
        inputs=inputs, previous=previous, side=side, mesh=mesh)


def _apply_inputs(chart: ir.Chart, raw: Optional[Dict[str, Any]], catalog: Any = None
                  ) -> Tuple[ir.Chart, Optional[Dict[str, Any]]]:
    """Fold typed start inputs into the chart before it is snapshotted
    (:mod:`.inputs`): ``data.inputs``, invariant rules and monitors,
    acceptance checks. ``(chart, values)``; values ``None`` when the chart
    declares no inputs and none were given."""
    schema = (chart.meta or {}).get("inputs") or {}
    if (chart.meta or {}).get("inputs_applied"):
        if raw:
            raise FlowError(f"{chart.name}: this chart was already started with inputs")
        return chart, (chart.data or {}).get("inputs")
    if not schema and not raw:
        return chart, None
    try:
        from . import inputs as inputs_mod
    except ImportError:  # pragma: no cover - a runtime without typed inputs
        raise FlowError("typed start inputs are not available in this version")
    if raw is not None and not isinstance(raw, dict):
        raise FlowError("inputs must be an object of name -> value")
    values, errors = inputs_mod.normalize(schema, raw or {},
                                          (chart.meta or {}).get("input_constraints"), catalog)
    if errors:
        raise FlowError("invalid inputs: " + "; ".join(f"{k}: {v}" for k, v in errors.items()))
    try:
        return inputs_mod.apply(chart, values), values
    except ValueError as exc:
        raise FlowError(str(exc))


def _gate_waits(state: Dict[str, Any], chart: Optional[ir.Chart],
                _depth: int = 0) -> List[str]:
    """What only a person may release in a run: a user choice, an open ask,
    a halt, a loop or visit limit."""
    out = []
    for a in state.get("approvals") or []:
        kind = a.get("kind")
        out.append(f"monitor {a.get('monitor')}" if kind == HOLD_HALT
                   else f"{kind} on {a.get('label') or a.get('node') or a.get('instance')}")
    if chart is not None:
        for iid, inst in (state.get("inst") or {}).items():
            if inst.get("await") != AW_CHOOSE:
                continue
            try:
                node = chart.node(inst["node"])
            except ir.IRError:
                continue
            if ir.CHOOSER_USER in ir.chooser_set(node):
                out.append(f"user choice {node.label or iid}")
    # A nested delegation run that waits on a person is the parent's wait
    # too: replacing the parent would abort it (G2).
    if _depth < 4:
        for rec in [*(state.get("delegations") or {}).values(),
                    *(state.get("calls") or {}).values()]:
            nested = rec.get("nested")
            if not nested or rec.get("status") not in OPEN_DELEGATION + (CALL_OPEN,):
                continue
            try:
                child = Run.load(RunStore(nested["cwd"], nested["scope"]))
            except (StoreError, KeyError, ir.IRError):
                continue
            if child.state.get("status") not in LIVE_STATUSES:
                continue
            out.extend(f"{w} (nested run {nested['scope']})"
                       for w in _gate_waits(child.state, child.chart, _depth + 1))
    return out


def default_driver(scope: Optional[str] = None) -> str:
    """The session a run started now belongs to: the starter's session
    (``$CLAUNCH_SESSION``), else the session the scope names.

    For a starter that is a session (its MCP server, its CLI). A process that
    starts runs for others -- the daemon -- passes :func:`scope_driver`
    instead: its environment names no caller (claunch-2yiij)."""
    env = request_context.getenv(store_mod.SESSION_ENV, "").strip()
    if env:
        return env
    return scope_driver(scope)


def scope_driver(scope: Optional[str]) -> str:
    """The session ``scope`` names, or ``""`` for the default slot."""
    scope = (scope or "").strip()
    return "" if scope in ("", store_mod.DEFAULT_SCOPE) else store_mod.session_of(scope)


def _carry_checks(chart: ir.Chart, raw: Optional[Dict[str, Any]], st: RunStore
                  ) -> Optional[Dict[str, Any]]:
    """An agent's forced start keeps the invariants and acceptance items of
    the live run it replaces (H1): an agent may add checks on itself, never
    drop the ones a person gave. Items are merged per input name, the old
    ones first, duplicates once."""
    try:
        from .inputs import CHECK_TYPES
    except ImportError:  # pragma: no cover
        return raw
    try:
        old = st.load_state() if st.exists() else {}
    except StoreError:
        return raw
    if old.get("status") not in LIVE_STATUSES:
        return raw
    before = ((old.get("data") or {}).get("inputs") or {})
    schema = (chart.meta or {}).get("inputs") or {}
    out = dict(raw or {})
    for name, spec in schema.items():
        if (spec or {}).get("type") not in CHECK_TYPES:
            continue
        kept = [i for i in before.get(name) or [] if isinstance(i, dict)]
        if not kept:
            continue
        merged: List[Any] = []
        for item in kept + list(out.get(name) or []):
            if item not in merged:
                merged.append(item)
        out[name] = merged
    return out


def _start_txn(chart: ir.Chart, *, cwd: Optional[str] = None, scope: Optional[str] = None,
               params: Optional[Dict[str, Any]] = None, caps: Any = None,
               force: bool = False, now: Optional[float] = None,
               driver: Optional[str] = None, caller: str = CALLER_USER,
               inputs: Optional[Dict[str, Any]] = None,
               side: Optional[Dict[str, Any]] = None,
               next_round_of: Optional[str] = None,
               mesh: Optional[str] = None, catalog: Any = None,
               driver_parent: Optional[str] = None,
               context: Optional[str] = None,
               ) -> Dict[str, Any]:
    """The body of :func:`start`, run whole on the caller's thread.

    The slot lock is held from the first read to the save, so the snapshot
    keeps its place in the order (written once per run, before the state,
    refusing to overwrite) and nothing else can change the slot in between.
    The daemon calls it on a worker thread for the whole of it
    (``daemon/cflow2_web.start_run_async``, claunch-lrt95.6).
    """
    if chart.kind != ir.KIND_WORKFLOW:
        raise FlowError(f"{chart.name} is a {chart.kind}; only a workflow can be started")
    ir.validate(chart)
    if store_mod.side_of(store_mod.normalize_scope(scope)) and side is None:
        raise FlowError(f"scope {scope!r} is a side run's slot; a side run is started "
                        f"from its session's main run (start_side, flow_start side)")
    if force and caller != CALLER_USER:
        inputs = _carry_checks(chart, inputs, RunStore(cwd, scope))
    chart, input_values = _apply_inputs(chart, inputs, catalog)
    problems = check_shell_refs(chart)
    if problems:
        raise FlowError("refused: " + "; ".join(problems))
    values = _validate_params(chart, params)
    st = RunStore(cwd, scope)
    who = default_driver(st.scope) if driver is None else str(driver or "")
    # claunch-fnu6g C: a run that writes the tree needs an rw driver
    from . import access_gate

    try:
        access_note = access_gate.check_start(chart, driver=who, caller=caller,
                                              trusted=caller == CALLER_USER)
    except access_gate.AccessRefused as exc:
        raise FlowError(str(exc)) from None
    previous: Optional[Dict[str, Any]] = None
    # The one caller that may bring the slot directory into being
    # (claunch-q5pmp: every other lock answers a run-less path with
    # "no cflow2 run ..." instead of leaving a directory behind).
    with st.lock(create=True):
        if st.exists():
            try:
                old = st.load_state()
            except StoreError:
                old = {}
            previous = old
            if next_round_of is not None and (
                    old.get("run_id") != next_round_of
                    or not (old.get("next_round") or {}).get("auto")
                    or store_mod.recovery_held(old)):
                raise FlowError("the next-round request was withdrawn or the slot changed")
            if old.get("status") in LIVE_STATUSES:
                if not force:
                    raise FlowError(
                        f"a cflow2 run ({old.get('workflow')}, {old.get('run_id')}) is still "
                        f"{old.get('status')} here; continue it, or abort it first"
                    )
                old_run = Run.load(st, now)
                gates = _gate_waits(old_run.state, old_run.chart)
                if caller != CALLER_USER and gates:
                    raise FlowError(
                        f"refused: the live run waits on a person ({'; '.join(gates)}); a "
                        f"forced start would discard that. Ask the user to answer it, or to "
                        f"abort the run themselves ('claunch cflow2 abort')")
                _abort(old_run, "replaced by a forced start")
                old_run.save()
                previous = old_run.state
            st.archive(old.get("run_id"))
        elif st.chart_path.exists():
            st.chart_path.unlink()
        prev_for_run = (previous if (previous or {}).get("workflow") == chart.name
                        else None)
        run_id, state = _new_run_state(
            st, chart, params=values, data=chart.data, caps=_caps_to_json(caps),
            driver=who, now=now, previous=prev_for_run, side=side, mesh=mesh,
            driver_parent=str(driver_parent or "").strip(), context=context)
        # The one snapshot of the run's definition.
        st.write_chart(chart)
        r = _new_run_finish(
            st, chart, run_id, state, params=values, driver=who, now=now,
            inputs=input_values, previous=prev_for_run, side=side, mesh=mesh)
        r.save()
        # The new run owns the slot: a driver marker the previous sessionless
        # start left no longer describes it (claunch-miiov). The CLI writes a
        # fresh one when this start too came from outside a session.
        store_mod.clear_driver_marker(st.dir)
    r.run_after()
    out = status(cwd=cwd, scope=scope, now=now, tick=False)
    if access_note:
        out["access_check"] = access_note
    return out


def start(chart: ir.Chart, *, cwd: Optional[str] = None, scope: Optional[str] = None,
          params: Optional[Dict[str, Any]] = None, caps: Any = None,
          force: bool = False, now: Optional[float] = None,
          driver: Optional[str] = None, caller: str = CALLER_USER,
          inputs: Optional[Dict[str, Any]] = None,
          side: Optional[Dict[str, Any]] = None,
          next_round_of: Optional[str] = None,
          mesh: Optional[str] = None, catalog: Any = None,
          driver_parent: Optional[str] = None,
          context: Optional[str] = None) -> Dict[str, Any]:
    """Start a run of ``chart`` in the (cwd, scope) slot; returns :func:`status`.

    ``context`` is the free text the person typed with the start (the
    dashboard's "context for the run", a new session's workflow context). It
    is kept on the run whatever the chart declares and :func:`describe`
    returns it, so the driver reads it from flow_status (claunch-s9f1t); a
    chart that declares a ``context`` param still gets it there as well.

    ``catalog`` checks the start inputs that declare ``options:`` (see
    :mod:`.inputs`; ``claude_launcher.input_options.Catalog``). Without one
    they are checked as plain strings.

    ``mesh`` is the mesh the run's asks are routed in (``state.mesh``,
    claunch-5itbf). The callers that know the session pin it here: the daemon
    from the mesh the session was enrolled in, the MCP and CLI starts from
    the one team mesh the driver is in (:func:`.asks.home_mesh`). Empty
    leaves it to the roster at each ask, which is ambiguous once the driver
    is in several meshes; :func:`set_mesh` names it later.

    ``next_round_of`` (:func:`start_next_round`): the run whose auto
    next-round request this start fulfils; under the lock the slot must still
    hold that run with the request, or the start is refused.

    ``driver_parent`` is the session that spawned ``driver``
    (``DRIVER_PARENT``): the one agent-side hand that may answer this run's
    person gates (claunch-vjp4y). The MCP start asks the daemon for it; empty
    means no parent is known and every gate stays a person's.

    ``driver`` is the session that drives the run -- its identity for asks
    and for the MCP tools' authority (default :func:`default_driver`). A
    finished run in the slot is archived first. A live one refuses the start
    unless ``force`` (it is then aborted and archived); an agent's force
    (``caller`` agent) is refused while that run waits on a person.
    """
    return _start_txn(
        chart, cwd=cwd, scope=scope, params=params, caps=caps, force=force, now=now,
        driver=driver, caller=caller, inputs=inputs, side=side,
        next_round_of=next_round_of, mesh=mesh, catalog=catalog,
        driver_parent=driver_parent, context=context)


#: What :func:`announce_slot` reports. ``REGISTERED``: the clock will scan the
#: directory. ``NO_DAEMON``: nothing answered (a run works without a daemon,
#: so a start does not fail on this). ``REFUSED``: the daemon answered and
#: will not scan the directory -- the run there does not move, so a start
#: must say so (claunch-miiov).
ANNOUNCE_REGISTERED = "registered"
ANNOUNCE_NO_DAEMON = "no-daemon"
ANNOUNCE_REFUSED = "refused"


def announce_slot(cwd: Optional[str] = None, scope: Optional[str] = None) -> Dict[str, str]:
    """Tell the daemon where the slot just started lives (claunch-gwxi6).

    ``start`` usually runs in the session's own process (its MCP server or
    the CLI), so the daemon does not see it: the clock scans the directories
    its live sessions stand in. A start from a shell that ``cd``-ed into
    another checkout leaves a slot in a directory outside that set, and the
    clock never ticks it -- its waits stall and its person gate reaches
    neither ``/api/gates`` nor a card. This posts the slot's directory so the
    clock scans it while the slot lives.

    The answer is what the daemon said, not that the post was sent: a clock
    that refused the directory (no slot there it drives, or the scan set is
    full) leaves the run exactly as stalled as no announcement at all, and
    the caller has to be able to tell (claunch-miiov). Returns
    ``{"state": ..., "why": ...}`` with the states above."""
    from .. import daemon_client

    try:
        client = daemon_client.connect()
        if client is None:
            return {"state": ANNOUNCE_NO_DAEMON, "why": "no daemon answered"}
        path = store_mod.resolve_cwd(cwd)
        name = store_mod.normalize_scope(scope)
        answer = client.post("/api/cflow2/slot", {"cwd": str(path), "scope": name})
        if not isinstance(answer, dict):
            return {"state": ANNOUNCE_NO_DAEMON,
                    "why": "the daemon's answer was not an object"}
        if answer.get("remembered"):
            return {"state": ANNOUNCE_REGISTERED, "why": ""}
        return {"state": ANNOUNCE_REFUSED,
                "why": str(answer.get("why") or "the daemon did not say why")}
    except Exception as exc:  # noqa: BLE001 - a hint, not part of the start
        return {"state": ANNOUNCE_NO_DAEMON, "why": f"{type(exc).__name__}: {exc}"}


def _find(r: Run, ref: Optional[str], kinds: Tuple[str, ...], what: str,
          pred: Optional[Callable[[str], bool]] = None) -> str:
    cands = [iid for iid, inst in r.inst.items() if inst.get("await") in kinds
             and (pred is None or pred(iid))]
    if ref:
        if ref in cands:
            return ref
        hits = [iid for iid in cands
                if r.inst[iid]["node"] == ref or r.node_of(iid).label == ref]
        if not hits:
            # a label as status shows it (claunch-tm5ki); tried only after the
            # node id and the own label, so a reference that named one node
            # before still does
            hits = [iid for iid in cands if shown_label(r.chart, r.node_of(iid)) == ref]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise FlowError(f"{ref!r} names several active {what}s ({', '.join(sorted(hits))}); "
                            f"pass the instance id")
        raise FlowError(f"no active {what} {ref!r} (active: {', '.join(sorted(cands)) or 'none'})")
    if len(cands) == 1:
        return cands[0]
    if not cands:
        raise FlowError(f"no {what} is active right now")
    raise FlowError(f"several {what}s are active ({', '.join(sorted(cands))}); name one")


# -- authority (the MCP tools) ---------------------------------------------------


def _assignee(state: Dict[str, Any], rec: Dict[str, Any]) -> str:
    """Who carries out a delegation: the driver for a sub-agent, the child
    session for a session or fork delegation (``assignee``, else ``child``)."""
    if rec.get("executor") == ir.EXEC_SUBAGENT:
        return driver_of(state)
    if rec.get("executor") in ir.SESSION_EXECUTORS:
        return str(rec.get("assignee") or rec.get("child") or "")
    return ""


def acting_session(state: Dict[str, Any]) -> str:
    """The session a run's triggers act on (doc 2.7, principal ``driver``):
    the run's driver, or -- a nested delegation run -- the session that
    carries out that delegation (read now: a session delegation's child may
    be spawned after the nested run opened). ``""`` when there is none."""
    drv = driver_of(state)
    if drv:
        return drv
    link = state.get("parent")
    if not link:
        return ""
    try:
        pstate = RunStore(link["cwd"], link["scope"]).load_state()
    except (StoreError, KeyError, TypeError):
        return ""
    rec = (pstate.get("delegations") or {}).get(link.get("delegation"))
    return _assignee(pstate, rec) if isinstance(rec, dict) else ""


def may_drive(state: Dict[str, Any], session: str) -> bool:
    """Whether ``session`` may operate the run ``state``: it is the run's
    driver, or the run is a nested delegation run and ``session`` is the
    assignee of that delegation."""
    session = str(session or "").strip()
    drv = driver_of(state)
    if drv:
        if session == drv:
            return True
    elif not session and not state.get("parent"):
        return True  # an unmanaged run operated from an unmanaged shell
    link = state.get("parent")
    if link and session:
        try:
            pstate = RunStore(link["cwd"], link["scope"]).load_state()
        except (StoreError, KeyError):
            return False
        rec = (pstate.get("delegations") or {}).get(link.get("delegation"))
        if rec is not None and rec.get("status") in OPEN_DELEGATION \
                and _assignee(pstate, rec) == session:
            return True
    return False


def authorize(*, cwd: Optional[str], scope: Optional[str], session: str,
              gate: bool = False) -> str:
    """Refuse an agent's call on a run it does not drive (no run: nothing to
    refuse; starting is checked by the caller).

    ``gate=True`` widens the door to the one case a non-driver has over a run
    that is not its own: the driver's parent session reading the gates its
    child waits on (``gate_authority``). Returns the authority the call
    stands on -- ``CALLER_AGENT`` for the driver, ``CALLER_PARENT`` for the
    parent -- so the caller can journal which hand answered.
    """
    st = RunStore(cwd, scope)
    if not st.exists():
        return CALLER_AGENT
    try:
        state = st.load_state()
    except StoreError:
        return CALLER_AGENT
    if may_drive(state, session):
        return CALLER_AGENT
    if gate:
        authority = gate_authority(state, session)
        if authority == CALLER_PARENT:
            return CALLER_PARENT
    drv = driver_of(state) or "no session"
    raise FlowError(
        f"the cflow2 run in {st.cwd} scope {st.scope!r} is driven by {drv}; "
        f"{session or 'an unmanaged caller'} may not operate it. Work your own run "
        f"(omit scope and cwd)")


def _check_delegation_authority(r: Run, rec: Dict[str, Any], session: str,
                                what: str) -> None:
    session = str(session or "").strip()
    ex = rec.get("executor")
    if rec.get("nested") and what == "submit":
        raise FlowError(
            f"delegation {rec['id']} runs as the nested run {rec['nested']['scope']!r}: "
            f"drive it with the flow_* tools under that scope; its result comes back on its "
            f"own")
    if ex == ir.EXEC_SUBAGENT:
        if may_drive(r.state, session):
            return
    elif ex in ir.SESSION_EXECUTORS:
        assignee = _assignee(r.state, rec)
        if session and session == assignee:
            return
        if what == "brief" and may_drive(r.state, session):
            return
        raise FlowError(f"delegation {rec['id']} is carried out by session "
                        f"{assignee or '(not spawned yet)'}; only it may {what} here")
    raise FlowError(f"delegation {rec['id']} belongs to the run driven by "
                    f"{driver_of(r.state) or 'no session'}; {session or 'this caller'} may "
                    f"not {what} it")


def _receipt_ok(r: Run, path: Path) -> bool:
    """A receipt is read only from the run's receipts directory or the
    caller's ``$CLAUNCH_SCRATCH`` (real paths: no link leads out)."""
    try:
        real = Path(os.path.realpath(str(path)))
    except (OSError, ValueError):
        return False
    roots = [r.store.receipts_dir]
    scratch = request_context.getenv("CLAUNCH_SCRATCH", "").strip()
    if scratch:
        roots.append(Path(scratch))
    for root in roots:
        try:
            base = Path(os.path.realpath(str(root)))
        except (OSError, ValueError):
            continue
        if real == base or base in real.parents:
            return True
    return False


# -- verify ------------------------------------------------------------------

#: ``(command, cwd, env, timeout) -> (exit code, output[, timed_out])``
VerifyRunner = Callable[[Any, str, Dict[str, str], float], Tuple[Any, ...]]

_VERIFY_THREADS: List[threading.Thread] = []
_VERIFY_GUARD = threading.Lock()


def verify_spec(node: ir.Node) -> Optional[Dict[str, Any]]:
    """A task's ``verify`` as ``{run, timeout}`` (older charts stored the
    command string or argv list as written)."""
    raw = node.get("verify")
    if raw is None or raw == "" or raw == []:
        return None
    if isinstance(raw, dict):
        run = raw.get("run", raw.get("command"))
        timeout = raw.get("timeout")
    else:
        run, timeout = raw, None
    if not run:
        return None
    return {"run": run, "timeout": float(timeout) if timeout else DEFAULT_VERIFY_TIMEOUT}


def _env_name(name: str) -> str:
    return "CFLOW_IN_" + re.sub(r"[^A-Za-z0-9]", "_", str(name)).upper()


def _env_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError, RecursionError):
        return ""


def engine_env(cwd: Optional[str] = None) -> Dict[str, str]:
    """The environment a cflow2 command runs with: the caller's environment,
    plus a git identity when that environment resolves none.

    The daemon starts without ``GIT_CONFIG_GLOBAL``, so a verification
    command that writes a commit object -- ``tools/merge_ready.py`` leaving
    the preview ref its landing receipt stands for -- failed with ``Author
    identity unknown`` and the gate's answer lost its baseline without
    saying so (claunch-hq7aw). Only the daemon fills it: a stdio server or
    a CLI process carries the session's own environment, whose configured
    identity must stay the session's (``claunch-ol3w0`` is that path).

    This and :func:`claude_launcher.daemon.instance_manifest.engine_env`
    are the engine's two environment seams (verify/``do: run`` here,
    probes and v1 commands there); ``request_context.environ`` itself is not
    one -- gh, reposync and the worktree helpers read it too, and a daemon
    committer stamped on a session's rebase is exactly the leak this avoids.

    ``cwd`` is the directory the command will run in (the run's). The
    identity question is asked there, so a repository that keeps
    ``user.name``/``user.email`` only in its own ``.git/config`` answers
    yes and its author is not replaced by the engine's (claunch-hq7aw.1).
    """
    env = request_context.environ()
    if request_context.mode() == request_context.DAEMON:
        git_identity.ensure_git_identity(env, cwd=str(cwd or ""))
    return env


def verify_env(r: Run, iid: str, node: Optional[ir.Node] = None,
               data_names: Tuple[str, ...] = ()) -> Dict[str, str]:
    """The environment a verify command runs with: the process environment
    plus ``CFLOW2_RUN``, ``CFLOW2_NODE``, ``CFLOW2_INSTANCE``, ``CFLOW2_SCOPE``,
    every param as ``CFLOW_IN_<NAME>`` (the run's params, overlaid by the
    params of the procedure the task runs in), and the top-level run data as
    ``CFLOW_DATA_<NAME>``: scalars as text, the rest as JSON text up to 64KB,
    as a probe gets them (:func:`_value_env`; a scalar is passed whatever its
    size, as before). A name in ``data_names``
    (a ``${data.NAME}`` the runtime rewrote) is passed whatever its size.

    Non-scalars used to be left out, which left a verify no way to read a
    result a node had bound -- improv-leader-v2's sweep gate needs the
    repository its integrate step merged into (claunch-6xg).

    ``CLAUNCH_SESSION`` is the run's driver (else the session its scope
    names; blank for an unmanaged run), never the process's own. The daemon
    runs a verify for a person's report, a resolved move and a delegation's
    submit, and its environment names nobody (claunch-2yiij; before that, the
    terminal that started it): the gates under ``tools/`` that resolve "my
    checkout" and "my report" from that name answered about no session, or
    the wrong one (claunch-2yiij.2). A probe has the same rule
    (:func:`_probe_session`).

    The daemon's interpreter configuration stays with the daemon. A
    free-threading build is started with ``PYTHON_GIL=0``, and a plain
    (GIL) CPython refuses that variable during preinit -- before any of
    this code runs -- so a verify that inherited it never started at all
    (claunch-t9xko, claunch-jakfg). ``instance_manifest.engine_env`` takes
    it out for the v1 verify and the v2 probe; this is the same rule for
    cflow2's verify, which was the one caller left out (claunch-v3d4i)."""
    node = node or r.node_of(iid)
    env = engine_env(str(r.store.cwd))
    # The import stays inside the function, the way this module's other
    # daemon reaches do (:func:`default_probe_runner`): importing it at
    # module scope would make every ``cflow2`` user pay for a daemon module
    # it never touches.
    from ..daemon import instance_manifest

    for _var in instance_manifest.INTERPRETER_ONLY_ENV:
        env.pop(_var, None)
    env.update({
        "CFLOW2_RUN": str(r.state.get("run_id") or ""),
        "CFLOW2_NODE": node.label or node.id,
        "CFLOW2_INSTANCE": iid,
        "CFLOW2_SCOPE": str(r.state.get("scope") or ""),
        store_mod.SESSION_ENV: (str(r.state.get("driver") or "").strip()
                                or scope_driver(r.state.get("scope"))),
    })
    env.update(_input_env(r))
    params: Dict[str, Any] = dict(r.state.get("params") or {})
    params.update((r.env(iid) if iid in r.inst else {}).get("params") or {})
    for name, value in params.items():
        env[_env_name(name)] = _env_text(value)
    for name, value in (r.state.get("data") or {}).items():
        text = _env_text(value)
        scalar = value is None or isinstance(value, (str, int, float, bool))
        if scalar or len(text) <= 64 * 1024 or name in data_names:
            env[_data_env_name(name)] = text
    return env


#: ``$CFLOW_<NAME>`` inside an argv item (docs 2.3, 명령 안의 값 참조).
_ARGV_REF = re.compile(r"\$(CFLOW_[A-Za-z0-9_]*)")


def expand_argv(command: Any, env: Dict[str, str]) -> Any:
    """An argv command with each ``$CFLOW_<NAME>`` replaced by that
    variable of ``env`` (empty when unset), as a shell would for the string
    form. An argv runs without a shell, so nothing else would expand it --
    and a command the author wrote for a POSIX shell may use ``$VAR`` this
    function does not know about, which is why the string form is run by one
    (:func:`shell_command`) rather than left to the platform's default. Each
    value stays inside its one argument; it is never parsed as a command. A
    string command is returned unchanged."""
    if not isinstance(command, list):
        return command
    return [_ARGV_REF.sub(lambda m: str(env.get(m.group(1), "")), str(part))
            for part in command]


#: How a command string is handed to a shell: ``bash -c`` where one is
#: available, the platform default otherwise. ``cmd`` forces the latter; any
#: other value names a shell to run instead of ``bash``.
SHELL_ENV = "CLAUNCH_CFLOW_SHELL"

#: Values of :data:`SHELL_ENV` that mean "the platform's own shell".
_PLATFORM_SHELLS = ("cmd", "cmd.exe", "default", "platform")


def shell_command(command: Any) -> Tuple[Any, bool]:
    """``(command, shell)`` -- what :func:`subprocess.Popen` takes for one
    step command, so that a string command runs in a POSIX shell.

    Step commands are written for a POSIX shell: ``"$CFLOW_IN_KEY"``, ``a ||
    b``, ``true``. ``shell=True`` gives that on POSIX, and gives cmd.exe on
    Windows, where none of those work -- a string verify reached its program
    with the quotes still in it. Measured (claunch-2kz0r): the same
    coordinator verify answered ``passed`` under bash and ``key must be
    <canonical board directory>#<issue id>`` under cmd.exe, and a workflow
    cannot be written once for both.

    So a string command on Windows runs as ``bash -c <command>`` when a bash
    is on PATH (Git for Windows ships one) and as ``shell=True`` otherwise --
    on a machine with no POSIX shell, commands needing one could not have
    worked under any policy. The bash is :func:`posix_shell.find_posix_bash`,
    not ``shutil.which``: the ``bash`` under ``System32`` is Windows' WSL
    launcher and answers a command with an install notice instead of running
    it (claunch-5d0ni). An argv command keeps running without a shell,
    as it already does. ``CLAUNCH_CFLOW_SHELL`` overrides the choice: one of
    ``cmd``, ``cmd.exe``, ``default``, ``platform`` keeps the platform shell;
    anything else is a shell to run instead of ``bash``, on every platform.
    The variable is read from the caller (:func:`request_context.getenv`).
    """
    if not isinstance(command, str):
        return command, False
    # The caller's value: a session sets it for its own verify commands, so in
    # the daemon it comes from the request, not from the daemon's environment.
    override = (request_context.getenv(SHELL_ENV) or "").strip()
    if override.lower() in _PLATFORM_SHELLS:
        return command, True
    if override:
        return [override, "-c", command], False
    if os.name != "nt":
        return command, True
    bash = posix_shell.find_posix_bash()
    if not bash:
        return command, True
    return [bash, "-c", command], False


def default_verify_runner(command: Any, cwd: str, env: Dict[str, str],
                          timeout: float) -> Tuple[int, str, bool]:
    """Run a verify command: ``(exit code, output, timed_out)``. Output goes
    to a file, never a pipe, so a descendant that outlives the command cannot
    keep the reader waiting. Past ``timeout`` the whole process group is
    killed (exit 124)."""
    import tempfile

    command = expand_argv(command, env)
    command, shell = shell_command(command)
    kwargs: Dict[str, Any] = {}
    if os.name == "posix":
        kwargs["start_new_session"] = True
    with tempfile.TemporaryFile() as out:
        try:
            proc = subprocess.Popen(command, shell=shell, cwd=cwd, env=env, stdout=out,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    **kwargs)
        except OSError as exc:
            return 127, f"verify could not start: {exc}", False
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
        if os.name == "posix":
            # the command's whole group goes, also when it finished but left
            # children behind
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
        if timed_out:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        out.seek(0)
        text = out.read(4 * 1024 * 1024).decode("utf-8", errors="replace")
    if timed_out:
        return 124, text + f"\nverify timed out after {timeout:g}s", True
    return proc.returncode, text, False


# -- restart (docs 2.2, restart) ---------------------------------------------------

RESTART_PENDING = "pending"
RESTART_RUNNING = "running"
RESTART_SUCCEEDED = "succeeded"
RESTART_FAILED = "failed"
RESTART_INTERRUPTED = "interrupted"
RESTART_UNSUPPORTED = "unsupported"
RESTART_FINAL = (RESTART_SUCCEEDED, RESTART_FAILED, RESTART_INTERRUPTED, RESTART_UNSUPPORTED)
RESTART_OUTPUT_CHARS = 4000


def restart_command(spec: Optional[Dict[str, Any]], system: str) -> Optional[str]:
    """The command of a task's ``restart`` for host ``system`` (v1's
    ``Restart.command_for``): ``win*`` -> windows, ``linux``/``wsl`` -> linux."""
    spec = spec or {}
    system = (system or "").lower()
    if system.startswith("win"):
        return spec.get("windows")
    if system in ("linux", "wsl"):
        return spec.get("linux")
    return None


def _restart_view(rec: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    rec = rec or {}
    return {"status": rec.get("status") or RESTART_PENDING,
            **{k: rec.get(k) for k in ("requested_at", "completed_at", "exit_code", "output",
                                       "platform") if rec.get(k) is not None}}


def _require_restart_done(r: Run, iid: str, node: ir.Node) -> None:
    if not node.get("restart"):
        return
    rec = r.inst[iid]["frame"].get("restart") or {}
    st = rec.get("status") or RESTART_PENDING
    if st not in RESTART_FINAL:
        raise FlowError(
            f"task {node.label or node.id}: its restart is {st} -- the daemon runs it (an agent "
            f"never runs a restart itself) and types its result into this session; report "
            f"after that. Without a running daemon a person aborts the run")


def claim_restarts(*, platform: str, boot: str, cwd: Optional[str] = None,
                   scope: Optional[str] = None, now: Optional[float] = None
                   ) -> List[Dict[str, Any]]:
    """Claim every active task instance's restart that has not run in this
    visit (each instance is one visit). Daemon-only: the caller runs each
    ``kind: run`` action outside the lock and records it with
    :func:`complete_restart`. A ``running`` record of another daemon boot is
    marked ``interrupted`` and never run again -- the command may have
    restarted the daemon itself."""
    def op(r: Run) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        if r.status not in LIVE_STATUSES or _halted(r) or r.state.get("parent"):
            return out
        base = {"run": r.state.get("run_id"), "workflow": r.state.get("workflow"),
                "driver": driver_of(r.state) or None}
        for iid in sorted(r.inst, key=lambda k: int(k.rsplit("@", 1)[1])):
            inst = r.inst[iid]
            node = r.node_of(iid)
            spec = node.get("restart")
            if inst.get("await") != AW_TASK or not spec:
                continue
            frame = inst["frame"]
            rec = frame.get("restart")
            item = {**base, "instance": iid, "node": node.id,
                    "label": shown_label(r.chart, node) or node.id}
            if rec:
                if rec.get("status") == RESTART_RUNNING and rec.get("boot") != boot:
                    rec.update(status=RESTART_INTERRUPTED, completed_at=store_mod.utcnow())
                    r.emit("restart_interrupted", node=node.id, instance=iid,
                           boot=rec.get("boot"))
                    out.append({**item, "kind": "interrupted"})
                continue
            command = restart_command(spec, platform)
            refused = ir.restart_refusal(command) if command else None
            if refused:
                # a chart compiled before the allowlist, or built by hand: never run it
                frame["restart"] = {"status": RESTART_FAILED, "platform": platform,
                                    "requested_at": store_mod.utcnow(),
                                    "completed_at": store_mod.utcnow(), "boot": boot,
                                    "output": f"refused: restart command {refused}"}
                r.emit("restart_refused", node=node.id, instance=iid, platform=platform,
                       command=command, reason=refused)
                out.append({**item, "kind": "refused", "platform": platform,
                            "reason": refused})
                continue
            if not command:
                frame["restart"] = {"status": RESTART_UNSUPPORTED, "platform": platform,
                                    "requested_at": store_mod.utcnow(), "boot": boot}
                r.emit("restart_unsupported", node=node.id, instance=iid, platform=platform)
                out.append({**item, "kind": "unsupported", "platform": platform})
                continue
            token = secrets.token_hex(4)
            frame["restart"] = {"status": RESTART_RUNNING, "command": command,
                                "platform": platform, "boot": boot, "token": token,
                                "requested_at": store_mod.utcnow()}
            r.emit("restart_requested", node=node.id, instance=iid, platform=platform,
                   command=command)
            out.append({**item, "kind": "run", "command": command, "token": token,
                        "timeout": float(spec.get("timeout") or 120.0)})
        return out
    st = RunStore(cwd, scope)
    if not st.exists():
        return []
    return _mutate(cwd, scope, now, op)


def complete_restart(instance: str, token: str, exit_code: Optional[int], output: str, *,
                     cwd: Optional[str] = None, scope: Optional[str] = None,
                     now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Record a claimed restart's result; ``None`` when the instance left or
    the record is not the claimed one any more (nothing written)."""
    def op(r: Run) -> Optional[Dict[str, Any]]:
        inst = r.inst.get(instance)
        rec = (inst or {}).get("frame", {}).get("restart") or {}
        if not inst or rec.get("token") != token or rec.get("status") != RESTART_RUNNING:
            return None
        tail = (output or "")[-RESTART_OUTPUT_CHARS:]
        rec.update(status=RESTART_SUCCEEDED if exit_code == 0 else RESTART_FAILED,
                   exit_code=exit_code, output=tail, completed_at=store_mod.utcnow())
        node = r.node_of(instance)
        r.emit("restart_completed", node=node.id, instance=instance, exit_code=exit_code,
               output=tail)
        return {"run": r.state.get("run_id"), "workflow": r.state.get("workflow"),
                "instance": instance, "node": node.id,
                "label": shown_label(r.chart, node) or node.id,
                "exit_code": exit_code, "status": rec["status"],
                "driver": driver_of(r.state) or None}
    return _mutate(cwd, scope, now, op)


def _tail(text: str) -> str:
    lines = (text or "").rstrip().splitlines()[-VERIFY_TAIL_LINES:]
    out = "\n".join(lines)
    return out[-VERIFY_TAIL_CHARS:]


def _verify_prepare(r: Run, iid: str, node: ir.Node,
                    spec: Dict[str, Any]) -> Tuple[Any, Dict[str, str]]:
    """The command to run and its environment. A command string's value
    references become environment variable references (E1: no value is ever
    spliced into shell text); an argv list is used as written (a ``${...}``
    in it is refused, as the compiler does)."""
    run = spec["run"]
    if isinstance(run, str):
        problems = shell_ref_problems(run, f"task {node.label or node.id} verify")
        if problems:
            raise FlowError("; ".join(problems))
        names = tuple(m.group(2) for a, b, _q in _shell_refs(run)
                      for m in [_SHELL_REF.match(run[a + 2:b - 1].strip())]
                      if m and m.group(1) == "data")
        return _shell_command(run), verify_env(r, iid, node, names)
    problems = shell_ref_problems(run, f"task {node.label or node.id} verify")
    if problems:
        raise FlowError("; ".join(problems))
    return [str(x) for x in run], verify_env(r, iid, node)


def _run_verify(runner: Optional[VerifyRunner], command: Any, cwd: str,
                env: Dict[str, str], timeout: float) -> Dict[str, Any]:
    started = time.monotonic()
    try:
        res = tuple((runner or default_verify_runner)(command, cwd, env, timeout))
    except Exception as exc:  # noqa: BLE001 - a runner failure is a failed verify
        res = (127, f"verify could not run: {exc}", False)
    return {"code": res[0], "output": res[1] if len(res) > 1 else "",
            "timed_out": bool(res[2]) if len(res) > 2 else False,
            "seconds": round(time.monotonic() - started, 3)}


def _launch(fn: Callable[..., Any], *args: Any) -> None:
    """Run a verify job in the background (the MCP call that started it has
    already returned)."""
    t = threading.Thread(target=fn, args=args, daemon=True, name="cflow2-verify")
    with _VERIFY_GUARD:
        _VERIFY_THREADS[:] = [x for x in _VERIFY_THREADS if x.is_alive()]
        _VERIFY_THREADS.append(t)
    t.start()


def verify_join(timeout: Optional[float] = None) -> None:
    """Wait for the background verify jobs of this process (tests, shutdown)."""
    with _VERIFY_GUARD:
        threads = list(_VERIFY_THREADS)
    for t in threads:
        t.join(timeout)


def _moved_store_cwd(cwd: str, scope: str, session: str) -> str:
    """The checkout the run moved to while a verify ran, or ``""``.

    ``workspace activate``'s verify asks the daemon to move the session into
    the tree the workspace gate approved (claunch-fnu6g E), and the daemon
    moves the session's cflow2 run slots with it (``cflow2.relocate``). This
    job still holds the directory it started in, where the run no longer is:
    the result is applied where the slots now live, read from the session's
    saved work location. Empty when the original checkout still holds the run
    -- the common case, and every run that did not move.

    ``scope`` names the slot (``<session>@<daemon>``); the work location is
    keyed by the driving session (``session``), the name the move writes it
    under."""
    if RunStore(cwd, scope).exists():
        return ""
    try:
        from ..daemon import work_location

        rec = work_location.read(session) if session else None
    except Exception:  # noqa: BLE001 - no record, no move: nothing to fall back to
        return ""
    home = str((rec or {}).get("worktree") or "")
    return home if home and RunStore(home, scope).exists() else ""


def _verify_task_job(cwd: str, scope: str, iid: str, token: str,
                     runner: Optional[VerifyRunner], now: Optional[float]) -> None:
    st = RunStore(cwd, scope)
    snap = None
    try:
        snap = Run.load(st, now)
        inst = snap.inst.get(iid)
        if not inst or inst.get("await") != AW_VERIFY \
                or (inst["frame"].get("verify") or {}).get("token") != token:
            return
        node = snap.node_of(iid)
        spec = verify_spec(node) or {"run": "", "timeout": DEFAULT_VERIFY_TIMEOUT}
        command, env = _verify_prepare(snap, iid, node, spec)
        res = _run_verify(runner, command, str(st.cwd), env, spec["timeout"])
    except (FlowError, StoreError) as exc:
        command, res = None, {"code": 127, "output": str(exc), "timed_out": False, "seconds": 0}

    def op(r: Run) -> None:
        inst = r.inst.get(iid)
        if not inst or inst.get("await") != AW_VERIFY \
                or (inst["frame"].get("verify") or {}).get("token") != token:
            return
        _verify_apply(r, iid, command, res)
    try:
        _mutate(cwd, scope, now, op)
    except (FlowError, StoreError):
        # The run may have been moved out of ``cwd`` while this verify ran
        # (``workspace activate`` -> ``SessionManager.migrate``). Apply the
        # outcome where the run now lives; a store that is simply gone stays
        # gone.
        driver = str((snap.state if snap is not None else {}).get("driver") or "")
        moved = _moved_store_cwd(cwd, scope, driver)
        if moved:
            try:
                _mutate(moved, scope, now, op)
            except (FlowError, StoreError):
                pass


def _verify_apply(r: Run, iid: str, command: Any, res: Dict[str, Any]) -> None:
    inst = r.inst[iid]
    n = r.node_of(iid)
    v = inst["frame"]["verify"]
    tail = _tail(res["output"])
    fields = dict(node=n.id, instance=iid, command=command, exit=res["code"],
                  seconds=res["seconds"])
    if res["code"] != 0:
        inst["frame"].pop("verify", None)
        inst["await"] = AW_TASK
        why = (f"timed out after {v.get('timeout') or 0:g}s" if res["timed_out"]
               else f"exit {res['code']}")
        inst["frame"]["last_verify"] = {"exit": res["code"], "why": why, "tail": tail,
                                        "command": command}
        r.emit("verify_failed", tail=tail, timed_out=res["timed_out"] or None, **fields)
        return
    r.emit("verify_passed", **fields)
    if _halted(r):
        v["passed"] = True  # applied when the halt is released
        return
    inst["frame"].pop("verify", None)
    inst["frame"].pop("last_verify", None)
    r.emit("reported", node=n.id, instance=iid, outcome=v["outcome"], value=v.get("value"),
           text=v.get("text"), by=v.get("by"))
    _complete(r, iid, v["outcome"], v.get("value"))


def _task_for_report(r: Run, node: Optional[str]) -> str:
    """The task instance a report names; an instance still waiting for its
    ``ask`` (or its verify) is refused with what it waits on."""
    try:
        return _find(r, node, (AW_TASK,), "task")
    except FlowError:
        held = [iid for iid, inst in r.inst.items()
                if inst.get("await") in (AW_APPROVAL, AW_VERIFY)
                and (node in (None, "", iid, inst["node"], r.node_of(iid).label))]
        if len(held) == 1:
            if r.inst[held[0]].get("await") == AW_VERIFY:
                raise FlowError(f"task {r.node_of(held[0]).label or held[0]} was reported and "
                                f"its verify is running; call flow_status later") from None
            rec = (r.state.get("asks") or {}).get(r.inst[held[0]]["frame"].get("ask") or "")
            how = _ask_how(held[0], rec) if rec else ""
            raise FlowError(f"task {r.node_of(held[0]).label or held[0]} is not entered yet: "
                            f"it waits for its ask ({how})") from None
        raise


def report(node: Optional[str], outcome: str = ir.OUTCOME_OK, value: Any = None,
           text: Optional[str] = None, *, cwd: Optional[str] = None,
           scope: Optional[str] = None, now: Optional[float] = None,
           verify_runner: Optional[VerifyRunner] = None,
           by: Optional[str] = None) -> Dict[str, Any]:
    """Report an active task's result and advance.

    ``by`` names a reporter other than the driver -- ``user`` for a person
    forcing the task's outcome from the dashboard or the CLI (docs 2.11). It
    is journaled on ``reported`` (and ``verify_started``); the result is
    checked, verified and routed exactly as the driver's would be.

    An ``ok`` report of a task with ``verify`` does not apply at once: the
    task goes to ``verifying`` (journal ``verify_started``) and the command
    runs in the background, outside the run lock. This call returns at once
    with ``verifying``. When the command exits 0 the report applies
    (``verify_passed``, ``reported``); otherwise the task is active again with
    the output's tail in ``last_verify`` (``verify_failed``)."""
    job: Dict[str, Any] = {}

    def op(r: Run) -> None:
        _require_progress(r)
        if by is None:
            _require_no_move_request(r)
            _require_no_preempt(r)
        iid = _task_for_report(r, node)
        _report_task(r, iid, outcome, value, text, by, verify_runner, now, job)
        if by is not None:
            # A person's report answers a pending request to report this
            # same task: nothing is left for that request to grant.
            pending = pending_move(r.state)
            if pending and pending.get("kind") == MOVE_KIND_REPORT \
                    and pending.get("instance") == iid:
                r.emit("move_superseded", request=pending.get("id"), node=pending.get("node"),
                       reported=iid, by=by)
                r.state.pop(MOVE_REQUEST, None)
    _mutate(cwd, scope, now, op)
    return _with_verify_note(status(cwd=cwd, scope=scope, now=now, tick=False), job)


def _check_report(r: Run, iid: str, outcome: str, value: Any) -> Tuple[ir.Node, Any]:
    """The task ``iid`` may be reported with ``outcome``/``value`` now:
    its restart (if any) is done and the result matches its ``returns``.
    Answers the node and the value to record -- ``commit`` fields resolved to
    full hashes (:func:`resolve_commits`)."""
    n = r.node_of(iid)
    _require_restart_done(r, iid, n)
    errors = validate_result(returns_of(n), outcome, value,
                             qtypes=(r.chart.meta or {}).get("question_types") or {},
                             params=r.env(iid).get("params"))
    if errors:
        raise FlowError(f"report for {n.label or n.id} refused: " + "; ".join(errors)
                        + f". Declared returns: {json.dumps(returns_of(n))}")
    try:
        value = resolve_commits(returns_of(n), outcome, value, _commit_checkout(r))
    except FlowError as exc:
        raise FlowError(f"report for {n.label or n.id} refused: {exc}") from None
    return n, value


def _report_task(r: Run, iid: str, outcome: str, value: Any, text: Optional[str],
                 by: Optional[str], verify_runner: Optional[VerifyRunner],
                 now: Optional[float], job: Dict[str, Any]) -> None:
    """Apply a report of the active task ``iid`` inside a mutation: an ``ok``
    of a task with ``verify`` starts the verify (``job`` is filled), any other
    report completes the task at once."""
    n, value = _check_report(r, iid, outcome, value)
    spec = verify_spec(n) if outcome == ir.OUTCOME_OK else None
    if spec:
        token = secrets.token_hex(4)
        r.inst[iid]["await"] = AW_VERIFY
        r.inst[iid]["frame"]["verify"] = {
            "token": token, "started_at": r.now, "timeout": spec["timeout"],
            "outcome": outcome, "value": value, "text": text, "by": by,
        }
        r.emit("verify_started", node=n.id, instance=iid, timeout=spec["timeout"], by=by)
        job.update(instance=iid, task=n.label or n.id, timeout=spec["timeout"])
        st = r.store
        r.after.append(lambda: _launch(_verify_task_job, str(st.cwd), st.scope, iid, token,
                                       verify_runner, now))
        return
    r.emit("reported", node=n.id, instance=iid, outcome=outcome, value=value, text=text,
           by=by)
    _complete(r, iid, outcome, value)


def _with_verify_note(payload: Dict[str, Any], job: Dict[str, Any]) -> Dict[str, Any]:
    if job:
        payload["verifying"] = job
        payload["note"] = (f"task {job['task']} is verifying (up to {job['timeout']:g}s, in the "
                           f"background); the report applies when it passes. Call flow_status "
                           f"later: a failure puts the task back with the output")
    return payload


#: Appended wherever the run stops on a person (claunch-g08xz): a person who
#: is not watching the driver's terminal does not see the brief written there.
#: The dashboard puts the gate itself on its notification channel, with its
#: answers, read from the run files (claunch-whm4e.1, app.js runGateSync);
#: flow_nudge (daemon/flow_nudge.py) adds the driver's one line to that card.
NUDGE_HINT = ("The user may not be watching this terminal. The dashboard already raises "
              "this on their notification channel by itself, a card with the answers "
              "(card, notification history, bell); after writing the brief, call "
              "flow_nudge(message) once to put its one-line summary on that card, then wait")


def _chooser_text(node: ir.Node) -> str:
    """How a definition spelled its chooser, for an error a person reads: the
    name as written, or the list (``chooser: [user, parent]``)."""
    raw = node.get("chooser")
    if isinstance(raw, (list, tuple)):
        return f"chooser: [{', '.join(str(x) for x in raw)}]"
    return f"chooser: {raw or ir.CHOOSER_AGENT}"


def _parent_pick_checks(r: Run, iid: str, n: ir.Node, option: str,
                        refusal: Optional[Dict[str, Any]] = None) -> None:
    """What a parent's pick on a person's gate must pass besides the option
    itself: the gate's ``delegate.allow`` list and its deadline.

    Both are the gate's own declarations, read from the ``choose`` node
    (``_choose_gate`` in the frontend normalises them):

    * ``delegate.allow`` -- the options a delegated answerer may take. A pick
      outside it is refused here rather than applied (claunch-rbn72.1): the
      ask side has enforced this since claunch-vjp4y.2
      (:func:`_delegated_refusal`), and a parent that could take any option
      through ``flow_select`` made the list advisory on the other door.
    * the deadline -- a gate opened as an ask expires
      (:func:`_ask_fall` -> ``resolution: human``), but the instance stays
      ``AW_CHOOSE`` and this door kept taking picks after it
      (claunch-rbn72.2). A person is not bound by it (docs 2.11: the deadline
      belongs to the routing group); the parent is the group it was given to.

    A gate that declares neither -- every gate written before delegation
    existed -- passes both checks unchanged.

    A refusal is **journaled before it is raised**: ``_mutate`` rolls a
    raise back with the rest of the write, so a refusal raised inside ``op``
    leaves no record at all (the trap claunch-rbn72 hit with
    ``ask_delegated_refused``). The message goes into ``refusal['why']`` and
    the caller raises it after the run is saved."""
    parent = driver_parent_of(r.state)
    allow = [str(a) for a in ((n.get("gate") or {}).get("delegate") or {}).get("allow") or []]
    if allow and str(option).casefold() not in {a.casefold() for a in allow}:
        why = (f"option {option!r} is not one {parent or 'the parent'} may take on "
               f"{n.label or n.id} (delegate.allow: {', '.join(allow)}); nothing was applied "
               f"and the question stays with the person")
        if refusal is not None:
            r.emit("select_delegated_refused", node=n.id, instance=iid, option=option,
                   allow=allow, channel="parent")
            refusal["why"] = why
            return
        raise FlowError(why)
    gate = _gate_open_choice_of(r, iid)
    if not gate or not gate.get("expired"):
        return
    why = (f"the parent's window on {n.label or n.id} closed at "
           f"{_iso(gate['expired'])}; the question is the person's now "
           f"(delegate timeout). Nothing was applied")
    if refusal is not None:
        r.emit("select_after_deadline", node=n.id, instance=iid, option=option,
               ask=gate.get("ask"), deadline=gate.get("expired"), channel="parent")
        refusal["why"] = why
        return
    raise FlowError(why)


def _gate_open_choice_of(r: Run, iid: str) -> Optional[Dict[str, Any]]:
    """The gate ask of a ``choose`` instance, if the run opened one, with
    ``expired`` set when its routing window ran out.

    Two sources have to agree for a parent's pick to be late rather than
    early: the ask record for this instance says a deadline passed and it is
    no longer with a routed group (``resolution`` left ``routing``/``asked``).
    An ask that routed to the parent and is still waiting there has not
    expired -- that is the ordinary case, and ``expired`` stays ``None``."""
    for rec in (r.state.get("asks") or {}).values():
        g = rec.get("gate") or {}
        if g.get("target") != GATE_CHOICE or str(g.get("instance") or "") != str(iid):
            continue
        if rec.get("status") != "open":
            return None
        if rec.get("resolution") in (RES_ROUTING, RES_ASKED):
            return None
        return {"ask": rec.get("id"), "resolution": rec.get("resolution"),
                "expired": rec.get("deadline") or r.now}
    return None


def _select_check(r: Run, node: Optional[str], option: str, *, caller: str, who: str,
                  reason: Optional[str],
                  person: Optional[bool] = None,
                  value: Any = None,
                  refusal: Optional[Dict[str, Any]] = None) -> Tuple[str, ir.Node, Dict[str, Any]]:
    """The checks every pick passes before it is taken: the caller's authority
    over a person's choice, the choice's own gate, the option and its guard,
    and the reason the choice asks for.

    Shared by :func:`select` (a person, the parent, the driver) and by a gate
    ask's answer (:func:`_gate_apply`), so a pick that arrives as a reply to
    the parent is judged by the same rules as one typed into ``flow_select``."""
    if person is None:
        person = caller == CALLER_USER
    if not person:
        _require_no_move_request(r)
        if caller != CALLER_PARENT:
            _require_no_preempt(r)
    if caller == CALLER_PARENT and gate_authority(r.state, who) != CALLER_PARENT:
        # the parent's hand is the one grant an agent-side caller has;
        # check it here too, so a caller that names the wrong hand is
        # refused at the engine and not only by the surface that called it
        raise FlowError(
            f"{who or 'this caller'} may not answer this run's person gate: only the "
            f"driving session's parent ({driver_parent_of(r.state) or 'none'}) answers "
            f"it in the hierarchy")
    iid = _find(r, node, (AW_CHOOSE,), "choice")
    n = r.node_of(iid)
    parts = ir.chooser_set(n)
    # An ``agent`` gate stays open to the driver's parent, as it was before
    # claunch-rbn72.3 (claunch-rbn72.3.1): only a person's gate was ever
    # restricted to the person and the parent, and the list spelling only
    # narrows that one. ``[user]`` / ``[parent]`` keep their meaning.
    parent_door = caller == CALLER_PARENT and ir.CHOOSER_AGENT in parts
    if caller != CALLER_USER and caller not in parts and not parent_door:
        # Who may take this pick is the definition's statement
        # (claunch-rbn72.3): ``user`` names the person and the parent,
        # ``[user]`` the person alone, ``agent`` the driver and its parent. A
        # person is always admitted -- they outrank every door here and may
        # take the driver's own choice as they always could.
        parent = driver_parent_of(r.state)
        extra = (f" Its parent {parent!r} may answer it too, with "
                 f"flow_select(scope={r.state.get('scope')!r})."
                 if parent and ir.CHOOSER_PARENT in parts else "")
        raise FlowError(
            f"choice {n.label or n.id} ({_chooser_text(n)}) is not yours to answer. "
            f"Present the options and your recommendation to the user; they pick with "
            f"'claunch cflow2 select {iid} <option>' or on the run page.{extra} "
            f"{NUDGE_HINT}"
        )
    if caller == CALLER_PARENT and ir.CHOOSER_PARENT in parts:
        _parent_pick_checks(r, iid, n, option, refusal)
    opts = {o["name"]: o for o in n.get("options") or []}
    if option not in opts:
        raise FlowError(f"no option {option!r} (options: {', '.join(opts)})")
    opt = opts[option]
    try:
        allowed = _guard(r, iid, opt.get("guard"))
    except expr_mod.ExprError as exc:
        raise FlowError(f"option {option!r} guard could not be evaluated: {exc}")
    if not allowed:
        raise FlowError(f"option {option!r} is not available now (when: {opt.get('guard')})")
    # a person may always answer without a reason (docs 2.11); the
    # requirement is the agent's
    if (n.get("require_reason") and not person
            and not (reason or "").strip()):
        raise FlowError(f"choice {n.label or n.id} requires a reason")
    _option_input_check([opt], option, reason, f"choice {n.label or n.id}")
    if opt.get("fields"):
        problems = option_value_problems(opt["fields"], value)
        if problems:
            raise FlowError(
                f"option {option!r} of {n.label or n.id} needs a value with its fields "
                f"(flow_select value): {'; '.join(problems)}")
    elif value is not None:
        raise FlowError(f"option {option!r} of {n.label or n.id} declares no fields; "
                        f"pick it without a value")
    return iid, n, opt


def option_value_problems(fields: Dict[str, Any], value: Any) -> List[str]:
    """What is wrong with ``value`` for a choose option's ``fields``
    (claunch-cb3kh); empty when it fits. A field is required unless its
    type ends in ``?``; a list type is the set of strings the field may be.
    Extra fields are refused: the picker's value is what the run hands on."""
    if not isinstance(value, dict):
        return [f"value must be an object with {', '.join(fields)}"]
    out: List[str] = []
    for fname, ftype in fields.items():
        if isinstance(ftype, list):
            if fname not in value or value[fname] is None:
                out.append(f"{fname} is required (one of {', '.join(ftype)})")
            elif value[fname] not in ftype:
                out.append(f"{fname} must be one of {', '.join(ftype)} "
                           f"(got {value[fname]!r})")
            continue
        optional = ftype.endswith("?")
        base = ftype[:-1] if optional else ftype
        if fname not in value or value[fname] is None:
            if not optional:
                out.append(f"{fname} is required ({base})")
            continue
        check = _TYPES.get(base)
        if check is not None and not check(value[fname]):
            out.append(f"{fname} must be {base} (got {type(value[fname]).__name__})")
    extra = sorted(set(value) - set(fields))
    if extra:
        out.append(f"unknown field(s) {', '.join(extra)} (fields: {', '.join(fields)})")
    return out


def select(node: Optional[str], option: str, reason: Optional[str] = None, *,
           caller: str = CALLER_AGENT, cwd: Optional[str] = None,
           scope: Optional[str] = None, now: Optional[float] = None,
           by: Optional[str] = None, value: Any = None) -> Dict[str, Any]:
    """Pick an option of an active ``choose``.

    ``value`` is what an option with ``fields:`` needs handed over with the
    pick (claunch-cb3kh); it is checked against those fields and its
    ``then`` reads it as ``$picked``. An option without fields takes none.

    ``caller`` is the authority the pick stands on: ``CALLER_USER`` for a
    person, ``CALLER_PARENT`` for the driver's parent session answering a
    ``chooser: user`` choice (claunch-vjp4y), ``CALLER_AGENT`` for the driver.
    ``by`` names the hand that picked -- the session name for a parent pick,
    the caller kind otherwise -- and is what ``person_picks`` and the journal
    record.

    A parent pick delegates the answer only: the person still may answer, the
    pacing window still holds, and a reason is still required where the choice
    demands one. Apart from the chooser check the parent is treated as an
    agent, not as a person.
    """
    person = caller == CALLER_USER
    who = str(by or "").strip() or caller
    refusal: Dict[str, Any] = {}

    def op(r: Run) -> None:
        _require_progress(r)
        iid, n, opt = _select_check(r, node, option, caller=caller, who=who, reason=reason,
                                    person=person, value=value, refusal=refusal)
        if refusal.get("why"):
            # a parent's pick the gate's own declaration refuses: journaled by
            # _parent_pick_checks, raised once the run is saved
            return
        frame = r.inst[iid]["frame"]
        held = frame.get("held")
        opens = _window_opens(r, n, opt)
        if not person and opens is not None and r.now < opens:
            if held and held.get("option") == option:
                held["reason"] = reason
                held["updated"] = r.now
                r.emit("select_held", node=n.id, instance=iid, option=option, reason=reason,
                       opens_at=opens, updated=True)
            else:
                if held:
                    r.emit("hold_cancelled", node=n.id, instance=iid, option=held.get("option"),
                           why=f"{who} chose {option}")
                frame["held"] = {"option": option, "reason": reason, "opens_at": opens,
                                 "since": r.now, "by": who}
                r.emit("select_held", node=n.id, instance=iid, option=option, reason=reason,
                       opens_at=opens)
            out["held"] = dict(frame["held"])
            return
        if held:
            frame.pop("held", None)
            r.emit("hold_cancelled", node=n.id, instance=iid, option=held.get("option"),
                   why=f"{who} chose {option}")
        override = person and opens is not None and r.now < opens
        _take_option(r, iid, n, opt, reason, who, override=override,
                     delegated=caller == CALLER_PARENT, value=value)
    out: Dict[str, Any] = {}
    _mutate(cwd, scope, now, op)
    if refusal.get("why"):
        raise FlowError(refusal["why"])
    payload = status(cwd=cwd, scope=scope, now=now, tick=False)
    if out.get("held"):
        h = out["held"]
        payload["held"] = h
        payload["note"] = (f"option {h['option']} is paced (interval): held until the window "
                           f"opens at {_iso(h['opens_at'])}. End your turn -- the daemon applies "
                           f"it then and wakes you. Choosing it again only updates the reason; "
                           f"choosing another option cancels the hold")
    return payload


#: Keys a batch step may carry (claunch-1uvx5.3): a task's report
#: (``node``, ``outcome``, ``value``, ``text``, and ``select`` -- the choice
#: that report opens) or a choice's pick (``node``, ``option``, ``reason``,
#: ``value``).
STEP_REPORT_KEYS = frozenset({"node", "outcome", "value", "text", "select"})
STEP_SELECT_KEYS = frozenset({"node", "option", "reason", "value"})


def batch_steps(steps: Any) -> List[Dict[str, Any]]:
    """``steps`` as the flat list :func:`report_steps` applies: each a
    ``report`` or a ``select`` with its node, a report's ``select`` moved to
    the step after it. A malformed list is refused whole, before anything is
    applied. Every step names its node: a later step's instance id is not
    known when the batch is written, so a label or node id is what it names,
    resolved against what is open when that step's turn comes."""
    if not isinstance(steps, list) or not steps:
        raise FlowError("'steps' must be a non-empty list of steps")
    flat: List[Dict[str, Any]] = []

    def node_of(step: Dict[str, Any], where: str) -> str:
        node = str(step.get("node") or "").strip()
        if not node:
            raise FlowError(f"{where} needs 'node' (the task's or choice's label, node id "
                            f"or instance)")
        return node

    for i, step in enumerate(steps, 1):
        where = f"step {i}"
        if not isinstance(step, dict):
            raise FlowError(f"{where} must be an object")
        if "option" in step:
            extra = sorted(set(step) - STEP_SELECT_KEYS)
            if extra:
                raise FlowError(f"{where} picks an option and takes only "
                                f"{', '.join(sorted(STEP_SELECT_KEYS))} (got {', '.join(extra)})")
            flat.append({"kind": "select", "node": node_of(step, where),
                         "option": str(step.get("option") or ""),
                         "reason": step.get("reason"), "value": step.get("value")})
            continue
        extra = sorted(set(step) - STEP_REPORT_KEYS)
        if extra:
            raise FlowError(f"{where} reports a task and takes only "
                            f"{', '.join(sorted(STEP_REPORT_KEYS))}; a pick names 'option' "
                            f"(got {', '.join(extra)})")
        node = step.get("node")
        node = str(node).strip() if node is not None else ""
        if not node and flat:
            node_of(step, where)
        flat.append({"kind": "report", "node": node or None,
                     "outcome": str(step.get("outcome") or ir.OUTCOME_OK),
                     "value": step.get("value"), "text": step.get("text")})
        sel = step.get("select")
        if sel is not None:
            if not isinstance(sel, dict) or "option" not in sel:
                raise FlowError(f"{where} 'select' must be an object with node, option "
                                f"and reason")
            extra = sorted(set(sel) - STEP_SELECT_KEYS)
            if extra:
                raise FlowError(f"{where} 'select' takes only "
                                f"{', '.join(sorted(STEP_SELECT_KEYS))} (got {', '.join(extra)})")
            flat.append({"kind": "select", "node": node_of(sel, f"{where} 'select'"),
                         "option": str(sel.get("option") or ""),
                         "reason": sel.get("reason"), "value": sel.get("value")})
    return flat


def _open_marks(payload: Dict[str, Any]) -> Dict[str, set]:
    """What a status payload has open that a batch must not run past, by
    instance: asks, waits (waits, awaits, invokes, mutexes, pauses), the
    choices only a person (or the parent) may take, and tasks verifying."""
    def ids(rows: Any, key: str = "instance") -> set:
        return {str(x.get(key) or x.get("instance") or x.get("ask") or "")
                for x in rows or () if isinstance(x, dict)}
    return {
        "asks": ids(payload.get("asks"), "ask"),
        "waits": ids(payload.get("waits")),
        "gates": {str(c.get("instance")) for c in payload.get("choices") or ()
                  if isinstance(c, dict)
                  and ir.CHOOSER_AGENT not in set(c.get("choosers") or [c.get("chooser")])},
        "verifying": ids(payload.get("verifying")
                         if isinstance(payload.get("verifying"), list) else ()),
    }


def _batch_halt(before: Dict[str, set], payload: Dict[str, Any]) -> Optional[str]:
    """Why a batch stops after a step, or ``None`` to go on: the run ended,
    the report went to its verify, a pick was held for its window, or the
    step opened an ask, a wait or a person's choice. Each of those is where
    separate calls would have stopped to wait too; a later step is never
    applied past one."""
    status_now = payload.get("status")
    if status_now not in LIVE_STATUSES:
        return f"the run is {status_now}"
    job = payload.get("verifying")
    if isinstance(job, dict):
        # this step's own report went to its verify (_with_verify_note)
        return (f"task {job.get('task')} is verifying in the background; its report "
                f"applies when the verify passes")
    if payload.get("held"):
        return (f"option {payload['held'].get('option')} is held until its window opens "
                f"at {_iso(payload['held'].get('opens_at'))}")
    after = _open_marks(payload)
    what = {"asks": "an ask", "waits": "a wait", "gates": "a person's choice",
            "verifying": "a verify"}
    for key, label in what.items():
        new = sorted(i for i in after[key] - before.get(key, set()) if i)
        if new:
            return f"the step opened {label} ({', '.join(new)})"
    return None


def _unissued_task(payload: Dict[str, Any], ref: Optional[str], shown: set, *,
                   cwd: Optional[str], scope: Optional[str]) -> Optional[str]:
    """The label of the open task a later batch step names when the driver
    was never given that task's brief, else ``None`` (claunch-1uvx5.3
    review). Issued means: the instance was open before this call (the
    driver's earlier replies carried it), or the journal has a ``reported``
    entry for the same node id from an earlier visit -- a visit is reported
    only by a driver that had its task. A ref that names no single open task
    is left to :func:`report` to refuse."""
    hits = [t for t in payload.get("tasks") or () if isinstance(t, dict)
            and ref in (t.get("instance"), t.get("node"), t.get("label"))]
    if len(hits) != 1:
        return None
    task = hits[0]
    if str(task.get("instance")) in shown:
        return None
    node_id = task.get("node")
    if any(e.get("event") == "reported" and e.get("node") == node_id
           and e.get("instance") != task.get("instance")
           for e in journal(cwd=cwd, scope=scope)):
        return None
    return str(task.get("label") or node_id)


def report_steps(steps: List[Dict[str, Any]], *, cwd: Optional[str] = None,
                 scope: Optional[str] = None, now: Optional[float] = None,
                 verify_runner: Optional[VerifyRunner] = None) -> Dict[str, Any]:
    """Apply results already in hand for consecutive nodes, in order
    (claunch-1uvx5.3): ``steps`` from :func:`batch_steps`, each a task's
    report or a choice's pick.

    Each step is its own :func:`report` or :func:`select` -- the same
    checks, the same lock-load-tick-save, the same journal entries as the
    call it stands for -- so a batch writes what the separate calls would
    have written. It stops at the first step that is refused (the node is not
    the one open, the outcome or value does not fit, the choice is not the
    driver's) and after any step that left the run waiting: a verify, a held
    pick, an ask, a wait, a person's choice, the run's end
    (:func:`_batch_halt`). A later step that reports a task the driver was
    never given (:func:`_unissued_task`: on its first visit, opened by an
    earlier step of this call) is not applied: the batch stops before it and
    the reply carries that task's brief. A refusal of the first step raises as the single
    call would, with nothing applied. Otherwise the reply is the status after
    the last applied step with ``batch``: how many applied, which, and where
    and why it stopped."""
    applied: List[Dict[str, Any]] = []
    stopped: Optional[Dict[str, Any]] = None
    first = status(cwd=cwd, scope=scope, now=now, tick=False)
    before = _open_marks(first)
    shown = {str(t.get("instance")) for t in first.get("tasks") or () if isinstance(t, dict)}
    payload: Optional[Dict[str, Any]] = None
    total = len(steps)
    for i, step in enumerate(steps):
        if applied and step["kind"] == "report" and payload is not None:
            fresh = _unissued_task(payload, step["node"], shown, cwd=cwd, scope=scope)
            if fresh:
                stopped = {"step": i + 1, "node": step["node"], "why": (
                    f"task {fresh} is opened now, on its first visit: its instructions "
                    f"(prompt, done_when, returns) are in this reply's tasks. Do it and "
                    f"report it in a new call")}
                break
        try:
            if step["kind"] == "report":
                out = report(step["node"], step["outcome"], step["value"], step["text"],
                             cwd=cwd, scope=scope, now=now, verify_runner=verify_runner)
            else:
                out = select(step["node"], step["option"], step["reason"],
                             caller=CALLER_AGENT, cwd=cwd, scope=scope, now=now,
                             value=step["value"])
        except FlowError as exc:
            if not applied:
                if total == 1:
                    raise
                raise FlowError(f"step 1 of {total} refused, nothing applied: {exc}") from None
            stopped = {"step": i + 1, "node": step["node"], "refused": str(exc)}
            break
        payload = out
        applied.append({"step": i + 1, "node": step["node"],
                        **({"outcome": step["outcome"]} if step["kind"] == "report"
                           else {"option": step["option"]})})
        if i + 1 < total:
            why = _batch_halt(before, out)
            if why:
                stopped = {"step": i + 2, "node": steps[i + 1]["node"], "why": why}
                break
            before = _open_marks(out)
    assert payload is not None
    batch: Dict[str, Any] = {"applied": len(applied), "of": total, "steps": applied}
    if stopped:
        batch["stopped"] = stopped
        batch["note"] = ("steps from 'stopped.step' on were not applied; read the open "
                         "work below and report or pick them as it allows")
    payload = dict(payload)
    payload["batch"] = batch
    return payload


def _iso(ts: Any) -> str:
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(ts)))
    except (TypeError, ValueError):
        return str(ts)


def _window_key(node: ir.Node, option: str) -> str:
    return f"{node_key(node)}:{option}"


#: State key of each fibonacci-paced option's step (claunch-az237.15), by
#: :func:`_window_key`: how many times in a row the option was taken. The
#: interval after the n-th take is ``interval x fib(n)``, up to ``pace.max``.
#: A take of another option of the same choice, or a person's act on the run,
#: clears it -- the next window is the base one again.
WINDOW_STEPS = "window_steps"


def _fib(n: int) -> int:
    """The n-th Fibonacci number from 1: 1, 1, 2, 3, 5, 8, ..."""
    a, b = 1, 1
    for _ in range(max(int(n), 1) - 1):
        a, b = b, a + b
    return a


def paced_seconds(base: float, pace: Optional[Dict[str, Any]], step: int) -> float:
    """The interval a ``pace`` gives after ``step`` repeats (claunch-az237.15).
    Without a pace (uniform) or before the first repeat it is ``base``; with
    ``strategy: fibonacci`` it is ``base x fib(step)``, never above
    ``pace.max``."""
    base = float(base)
    if not pace or pace.get("strategy") != "fibonacci" or int(step or 0) < 1:
        return base
    return min(base * _fib(int(step)), float(pace.get("max") or base))


def _option_interval(r: Run, node: ir.Node, opt: Dict[str, Any]) -> float:
    """The window an option's next take waits for: its ``interval``, grown by
    its ``pace`` over the takes in a row so far."""
    step = (r.state.get(WINDOW_STEPS) or {}).get(_window_key(node, opt["name"]), 0)
    return paced_seconds(float(opt["interval"]), opt.get("pace"), step)


def _window_steps_after_take(r: Run, node: ir.Node, option: str) -> None:
    """Count a take of ``option`` for its own pace and start every other
    paced option of the same choice over (claunch-az237.15): another branch
    chosen means a new wait, so its first window is the base one."""
    steps = r.state.setdefault(WINDOW_STEPS, {})
    for o in node.get("options") or []:
        if not o.get("pace"):
            continue
        key = _window_key(node, o["name"])
        if o["name"] == option:
            steps[key] = int(steps.get(key) or 0) + 1
        else:
            steps.pop(key, None)


def _poll_interval(node: ir.Node, frame: Dict[str, Any]) -> float:
    """How long after its last poll a probing wait polls again: ``poll``,
    grown by ``poll_pace`` over the polls in a row that answered the same
    (exit code, output tail) -- ``poll_step`` in the wait's frame."""
    base = float(node.get("poll") or DEFAULT_POLL)
    return paced_seconds(base, node.get("poll_pace"), int(frame.get("poll_step") or 0))


def _poll_step_after(frame: Dict[str, Any], key: str) -> None:
    """Advance a paced wait's step after a poll whose answer is ``key``: the
    same answer as the last poll counts one more, a different one starts
    over at 1 (the next interval is the base one). The key is the exit code
    and the output tail, so a probe whose output changes on every call (a
    clock, a counter) never grows -- it polls as a uniform one does."""
    if frame.get("poll_key") == key:
        frame["poll_step"] = int(frame.get("poll_step") or 0) + 1
    else:
        frame["poll_step"] = 1
        frame["poll_key"] = key


def _window_opens(r: Run, node: ir.Node, opt: Dict[str, Any]) -> Optional[float]:
    """When ``opt`` may be taken again (its ``interval`` after the slot's last
    take), or ``None`` for an unpaced option or one never taken."""
    interval = opt.get("interval")
    if not interval:
        return None
    if opt.get("pace"):
        interval = _option_interval(r, node, opt)
    if opt.get("batch"):
        view = _batch_view(r, opt)
        if view["count"] <= 0 or view["count"] >= view["size"]:
            return None
        return float(view["first_at"]) + float(interval)
    last = (r.state.get("windows") or {}).get(_window_key(node, opt["name"]))
    if last is None:
        return None
    return float(last) + float(interval)


def _batch_view(r: Run, opt: Dict[str, Any]) -> Dict[str, Any]:
    """What a batched option's window counts now: the records of its collection
    in the declared status (``count``), the arrival of the oldest (``first_at``,
    None when none wait) and the ``size`` that opens the window at once.

    A record's arrival is when it entered that status (``since``; ``at`` for a
    record written before ``since`` existed), so one that comes back to the
    status later (deferred, then requested again) is timed from its return. With
    ``expire`` a record that has held the status longer than that is left out:
    its window opened long ago, so it is no candidate for this one."""
    batch = opt["batch"]
    cs = (r.state.get("collections") or {}).get(batch["collection"])
    waiting = []
    for x in col_mod.items(cs, batch["status"]):
        t = x.get("since", x.get("at"))
        x["_t"] = None if t is None else float(t)
        if batch.get("expire") and x["_t"] is not None and r.now - x["_t"] > batch["expire"]:
            continue
        waiting.append(x)
    firsts = [x["_t"] for x in waiting if x["_t"] is not None]
    return {"count": len(waiting), "size": batch["size"],
            "first_at": min(firsts) if firsts else None}


def _held_opens(r: Run, node: ir.Node, held: Dict[str, Any]) -> float:
    """When a held choice's window opens: the time stored at hold for a plain
    interval, recomputed from the collection for a batched option (a candidate
    arriving after the hold can fill the batch and open the window early)."""
    opt = next((o for o in node.get("options") or [] if o["name"] == held.get("option")), None)
    # a fibonacci window is recomputed too: a person's act after the hold
    # brings it back to the base interval (claunch-az237.15)
    if opt is not None and (opt.get("batch") or opt.get("pace")):
        opens = _window_opens(r, node, opt)
        return 0.0 if opens is None else opens
    return float(held.get("opens_at") or 0)


def _batch_status(r: Run, opt: Dict[str, Any], opens: Optional[float]) -> Dict[str, Any]:
    """The batch a paced option gathers, for the status payload: ``count`` of
    ``size``, the oldest arrival and when the window opens (null: open now or
    nothing waits)."""
    view = _batch_view(r, opt)
    return {"collection": opt["batch"]["collection"], "status": opt["batch"]["status"],
            "count": view["count"], "size": view["size"], "interval": opt["interval"],
            "first_at": None if view["first_at"] is None else _iso(view["first_at"]),
            "opens_at": None if opens is None or r.now >= opens else _iso(opens),
            "opens_epoch": None if opens is None else opens}


def _take_option(r: Run, iid: str, n: ir.Node, opt: Dict[str, Any], reason: Optional[str],
                 by: str, override: bool = False, delegated: bool = False,
                 value: Any = None) -> None:
    option = opt["name"]
    # the gate stands only while nobody has taken it: a pick -- a person's,
    # the parent's through flow_select, a paced window's -- closes the gate
    # ask the parent may still be holding (claunch-vjp4y.2.1)
    _gate_close(r, target=GATE_CHOICE, instance=iid, why=f"{by} took {option!r}", by=by)
    r.inst[iid]["await"] = None
    r.inst[iid]["frame"]["option"] = option
    # the chooser's reason travels with the option: an ask opened under it
    # shows why it was reached (``_ask_because``, claunch-0rjnn.2)
    r.inst[iid]["frame"]["option_reason"] = reason
    r.inst[iid]["frame"]["option_by"] = by
    if opt.get("interval"):
        r.state.setdefault("windows", {})[_window_key(n, option)] = r.now
    if any(o.get("pace") for o in n.get("options") or []):
        _window_steps_after_take(r, n, option)
    if opt.get("fields"):
        r.inst[iid]["frame"]["option_value"] = value
    r.emit("selected", node=n.id, instance=iid, option=option, reason=reason, by=by,
           override=True if override else None,
           **({"delegated": True} if delegated else {}),
           **({"value": value} if opt.get("fields") else {}))
    if by == CALLER_USER or delegated:
        # a person's pick, or the driver's parent answering for the person
        # (claunch-vjp4y): both are instructions the driver must see, and the
        # ``by``/``delegated`` pair says which hand it came from.
        _person_acted(r)
        picks = r.state.setdefault(PERSON_PICKS, [])
        picks.append({"instance": iid, "node": n.id, "label": n.label or n.id,
                      "option": option, "reason": reason, "at": _iso(r.now),
                      "by": by, "delegated": bool(delegated)})
        del picks[:-PERSON_PICKS_KEPT]
    if opt.get("child"):
        env = None
        if opt.get("fields"):
            # ``$picked`` in the option's then (claunch-cb3kh)
            parent_vars = (r.inst[iid].get("env") or {}).get("vars") or {}
            env = {"vars": {**parent_vars, "picked": value}}
        _enter_child(r, iid, opt["child"], "option", env)
    else:
        _complete(r, iid, ir.OUTCOME_OK, value if opt.get("fields") else None)


def person_pick_words(payload: Dict[str, Any], option: str) -> Dict[str, str]:
    """What a nudge says about the pick a person just made, read from the
    status ``payload`` that :func:`select` returned: ``label`` (the choice)
    and ``note`` (`` -- their note: ...`` or empty). The note is cut at
    :data:`NUDGE_NOTE_LIMIT`; flow_status keeps it whole."""
    picks = payload.get(PERSON_PICKS) or []
    last = picks[-1] if picks and picks[-1].get("option") == option else {}
    reason = (last.get("reason") or "").strip()
    if len(reason) > NUDGE_NOTE_LIMIT:
        reason = reason[:NUDGE_NOTE_LIMIT] + f" ... (cut; whole note in {PERSON_PICKS})"
    return {"label": str(last.get("label") or "the open choice"),
            "note": f" -- their note: {reason}" if reason else ""}


def _release_hold(r: Run, iid: str, node: ir.Node) -> bool:
    """A held choice whose window opened: take it with the latest reason
    (``by: window``), or drop the hold when its option is no longer
    available. True when something changed."""
    frame = r.inst[iid]["frame"]
    held = frame.get("held") or {}
    if r.now < _held_opens(r, node, held):
        return False
    frame.pop("held", None)
    opt = next((o for o in node.get("options") or [] if o["name"] == held.get("option")), None)
    why = None
    if opt is None:
        why = "the option no longer exists"
    else:
        try:
            if not _guard(r, iid, opt.get("guard")):
                why = f"its guard is false now (when: {opt.get('guard')})"
        except expr_mod.ExprError as exc:
            why = f"its guard could not be evaluated: {exc}"
    if why:
        r.emit("hold_cancelled", node=node.id, instance=iid, option=held.get("option"), why=why)
        return True
    _take_option(r, iid, node, opt, held.get("reason"), "window")
    return True


def fork(group: Optional[str], with_: Optional[Dict[str, Any]] = None, *,
         cwd: Optional[str] = None, scope: Optional[str] = None,
         now: Optional[float] = None) -> Dict[str, Any]:
    """Add a member to a running ``group`` (its ``do`` must still be running).
    ``with`` may name only the procedure's declared params (none declared:
    no key at all); a required param without a default needs a non-null
    value."""
    out: Dict[str, Any] = {}

    def op(r: Run) -> None:
        _require_progress(r)
        _require_no_move_request(r)
        _require_no_preempt(r)
        groups = [iid for iid, inst in r.inst.items()
                  if r.chart.node(inst["node"]).type == ir.T_GROUP]
        if group and group in groups:
            gid = group
        else:
            hits = [g for g in groups if group in (None, "", r.inst[g]["node"],
                                                   r.node_of(g).label, r.node_of(g).get("name"))]
            if len(hits) != 1:
                raise FlowError(
                    f"no single running group {group!r} (running: {', '.join(groups) or 'none'})")
            gid = hits[0]
        n = r.node_of(gid)
        frame = r.inst[gid]["frame"]
        if frame.get("phase") != "do":
            raise FlowError(f"group {n.get('name')} is joining; members can be added only while "
                            f"its do-part runs")
        _group_fold(r, gid)
        if _group_full(frame, n):
            what = "running members" if _group_counts_live(n) else "members"
            raise FlowError(f"group {n.get('name')} is at its limit of "
                            f"{int(n.get('limit'))} {what}")
        if not _group_allows(r, gid, n):
            raise FlowError(f"group {n.get('name')} does not take members in this run "
                            f"(allow: {n.get('allow')} is false)")
        if with_ is not None and not isinstance(with_, dict):
            raise FlowError("'with' must be an object of parameter -> value")
        args = dict(with_ or {})
        decls = r.chart.node(n.get("member")).get("params") or {}
        unknown = sorted(set(args) - set(decls))
        if unknown:
            raise FlowError(f"group {n.get('name')}: fork refused -- unknown param(s) "
                            f"{', '.join(unknown)} (declared: {', '.join(decls) or 'none'})")
        missing = [k for k, d in decls.items()
                   if (d or {}).get("required") and _absent(args.get(k))
                   and "default" not in (d or {})]
        if missing:
            raise FlowError(f"group {n.get('name')}: fork refused -- missing required "
                            f"param(s) {', '.join(missing)} of procedure "
                            f"{r.chart.node(n.get('member')).get('proc')}; pass them in 'with' "
                            f"(null is no value)")
        # registered before entering: a member may finish synchronously
        member = f"{n.get('member')}@{int(r.state.get('seq') or 0) + 1}"
        frame["members"].append({"instance": member, "with": args})
        r.emit("group_fork", node=n.id, instance=gid, member=member, args=args)
        mid = _enter(r, n.get("member"), gid, "member", {"params": args})
        out.update({"group": gid, "member": mid})
    _mutate(cwd, scope, now, op)
    payload = status(cwd=cwd, scope=scope, now=now, tick=False)
    payload["forked"] = out
    return payload


def _group_allows(r: Run, gid: str, node: ir.Node) -> bool:
    """A group's ``allow`` guard, read in the group's own environment (no
    guard: it takes members). An expression that fails to evaluate refuses,
    like a false one: a member the definition did not mean to admit costs a
    copy of the driver."""
    try:
        return _guard(r, gid, node.get("allow"))
    except expr_mod.ExprError:
        return False


# -- dynamic calls (doc 2.12) ---------------------------------------------------

#: A call whose callee run has not finished.
CALL_OPEN = "running"
#: Calls deep: a callee may call again, up to this many frames below the
#: run that started the chain.
CALL_DEPTH_MAX = 4


def call_scope(scope: str, cid: str) -> str:
    return f"{scope}{store_mod.NESTED_SEP}{cid}"


def _call_chain(state: Dict[str, Any], _depth: int = 0) -> List[str]:
    """The procedures called above this run (outermost first). A callee's
    link carries its chain; a nested delegation run inherits the chain of
    the run that delegated it, so recursion and depth are counted across
    delegations too."""
    link = state.get("parent") or {}
    if link.get("call"):
        return list(link.get("chain") or [])
    if not link or _depth >= 16:
        return []
    try:
        return _call_chain(RunStore(link["cwd"], link["scope"]).load_state(), _depth + 1)
    except (StoreError, KeyError, TypeError):
        return []


#: How a call runs (docs 2.12.2): in the session that drives the calling
#: run, or in a quick-fork of it. ``auto`` (the default) forks when the task
#: declares ``fork_calls`` and the procedure ``forkable``; ``inline`` never.
CALL_MODE_AUTO = "auto"
CALL_MODE_INLINE = "inline"
CALL_MODE_FORK = "fork"
CALL_MODES = (CALL_MODE_AUTO, CALL_MODE_INLINE)
#: The fork of a fork-mode call: queued until the daemon decides, running
#: once a copy drives the callee, ``fallback`` when it went inline instead.
FORK_QUEUED = "queued"
FORK_RUNNING = "running"
FORK_FALLBACK = "fallback"
#: Who asked for a call: the driver (``flow_call``) or a person (the
#: dashboard's sub procedure picker, claunch-8t5r0.4).
CALL_BY_AGENT = "agent"
CALL_BY_USER = "user"
#: A call the engine itself issued for an ``invoke`` node (docs 2.17.1).
CALL_BY_ENGINE = "engine"


def _call_target(procedure: str, cwd: str):
    """``(chart, pack)`` of a call's procedure: a plain name from the layers,
    a ``<pack>:<procedure>`` from an installed pack (docs 2.12.1)."""
    from . import layers, procpacks

    if procpacks.is_qualified(procedure):
        hit = procpacks.find(procedure, cwd)
        chart = procpacks.load(procedure, cwd)
        return chart, (hit[0] if hit else None)
    if not layers.is_name(procedure):
        raise FlowError(f"call {procedure!r}: give a procedure name, not a path")
    return layers.load(procedure, cwd), None


def _role_specs(chart: Any, pack: Any) -> List[Tuple[str, Dict[str, Any]]]:
    specs = []
    own = (chart.meta or {}).get("filter_roles") if chart is not None else None
    if own:
        specs.append(("procedure", own))
    if pack is not None and pack.roles:
        specs.append((f"pack {pack.id}", pack.roles))
    return specs


def role_refusal(chart: Any, pack: Any, roles: Optional[Any]) -> str:
    """Why a session holding ``roles`` may not call this procedure ("" when
    it may): the procedure's own ``filter_roles`` and its pack's ``roles``
    must both admit one of the roles held (docs 2.12.1)."""
    from . import procpacks

    held = list(roles) if roles else []
    for what, spec in _role_specs(chart, pack):
        if not procpacks.admits(spec, held):
            shown = "+".join(held) if held else "no known role"
            return (f"{what} admits {procpacks.describe(spec)}; the calling session "
                    f"holds {shown}")
    return ""


def _held_for(cwd: Optional[str], scope: Optional[str], chart: Any, pack: Any,
              roles: Optional[Any]) -> Optional[Any]:
    """The roles to judge a call by: given by the caller (the daemon knows
    them), else read off the mesh -- only when some filter asks."""
    if roles is not None or not _role_specs(chart, pack):
        return roles
    from . import procpacks

    try:
        st = RunStore(cwd, scope)
        state = st.load_state()
    except (StoreError, OSError):
        return None
    return procpacks.held_roles(acting_session(state), state.get("mesh") or "",
                                str(st.cwd))


def callable_procedures(cwd: Optional[str] = None, scope: Optional[str] = None,
                        node: Optional[str] = None, *, roles: Optional[Any] = None,
                        catalog: bool = True, read_roles: bool = True) -> Dict[str, Any]:
    """Every procedure a task of this run could be asked to call, each with
    whether it can be called now and why not (docs 2.12.1): the active
    task's ``calls``, every installed pack's procedures, and -- ``catalog``
    -- the procedures of packs that are only in the package catalog. The
    same judgement :func:`call` refuses on, so a picker that offers an entry
    as available offers what the call accepts."""
    from . import layers, procpacks

    st = RunStore(cwd, scope)
    r = Run.load(st, None)
    state = r.state
    tasks = [iid for iid, inst in r.inst.items() if inst.get("await") == AW_TASK]
    calling = [iid for iid, inst in r.inst.items() if inst.get("await") == AW_CALL]
    target = None
    if node:
        target = next((iid for iid in tasks if iid == node or r.node_of(iid).id == node
                       or shown_label(r.chart, r.node_of(iid)) == node), None)
    elif len(tasks) == 1:
        target = tasks[0]
    tnode = r.node_of(target) if target else None
    declared = list((tnode.get("calls") if tnode is not None else None) or [])
    fork_caller = bool(tnode is not None and tnode.get("fork_calls"))
    if roles is None and read_roles:
        roles = procpacks.held_roles(acting_session(state), state.get("mesh") or "",
                                     str(st.cwd))
    run_why = ""
    if state.get("status") not in LIVE_STATUSES:
        run_why = f"the run is {state.get('status')}"
    elif _halted(r):
        run_why = "the run is halted"
    elif pending_move(state) is not None:
        run_why = "a move request is open on the run"
    elif target is None:
        run_why = ("a call is already open on the active task" if calling and not tasks
                   else "no active task to attach the call to" if not tasks
                   else "several tasks are active; name the one that calls")
    chain = _call_chain(state)
    out: List[Dict[str, Any]] = []
    seen = set()

    def add(name: str, source: str, pack: Any = None, installed: bool = True) -> None:
        if name in seen:
            return
        seen.add(name)
        entry: Dict[str, Any] = {"name": name, "source": source,
                                 "pack": pack.id if pack is not None else None,
                                 "installed": installed, "declared": name in declared}
        chart = None
        why = run_why
        try:
            if procpacks.is_qualified(name):
                chart = procpacks.load(name, str(st.cwd), installed_only=False)
            else:
                chart = layers.load(name, str(st.cwd))
        except Exception as exc:  # noqa: BLE001 - listed with its reason
            why = why or f"does not compile or resolve: {exc}"
        if chart is not None:
            entry.update({"description": chart.description or "",
                          "params": chart.params or {},
                          "returns": chart.returns or {},
                          "forkable": bool((chart.meta or {}).get("forkable")),
                          "filter_roles": (chart.meta or {}).get("filter_roles")})
            if chart.kind != ir.KIND_PROCEDURE:
                why = why or f"{chart.name} is a {chart.kind}, not a procedure"
            blocks = [k for k, d in (chart.params or {}).items()
                      if (d or {}).get("type") == "block"]
            if blocks and not why:
                why = f"block parameter(s) {', '.join(blocks)} need a call site"
        if pack is not None:
            entry["pack_roles"] = pack.roles
        if not installed and not why:
            why = f"pack {pack.id} is in the catalog only; install it into this workspace"
        if not why and source == "calls" and name not in declared:
            why = "the active task does not declare it in calls"
        if not why:
            why = role_refusal(chart, pack, roles)
        if not why and name in chain:
            why = f"recursive call: {' -> '.join(chain + [name])}"
        if not why and len(chain) >= CALL_DEPTH_MAX:
            why = f"call depth {CALL_DEPTH_MAX} reached"
        entry["mode"] = (CALL_MODE_FORK if fork_caller and entry.get("forkable")
                         else CALL_MODE_INLINE)
        entry["available"] = not why
        entry["why"] = why
        out.append(entry)

    for name in declared:
        hit = procpacks.find(name, str(st.cwd)) if procpacks.is_qualified(name) else None
        add(name, "calls", hit[0] if hit else None)
    for pack in procpacks.all_packs(str(st.cwd)):
        if not pack.installed and not catalog:
            continue
        for proc in pack.procedures:
            add(procpacks.qualify(pack.id, proc), "pack", pack, pack.installed)
    return {"run": state.get("run_id"), "scope": st.scope, "cwd": str(st.cwd),
            "task": target, "task_label": shown_label(r.chart, tnode) if tnode else None,
            "fork_calls": fork_caller, "roles": list(roles) if roles else None,
            "refusal": run_why, "procedures": out}


def _pack_calls(r: Run) -> List[str]:
    """The installed pack procedures visible from the run's directory, by
    qualified name (cached per status call on the Run)."""
    cached = getattr(r, "_pack_calls_cache", None)
    if cached is not None:
        return cached
    from . import procpacks

    try:
        names = [procpacks.qualify(p.id, proc)
                 for p in procpacks.installed(str(r.store.cwd)) for proc in p.procedures]
    except OSError:
        names = []
    try:
        setattr(r, "_pack_calls_cache", names)
    except AttributeError:
        pass
    return names


def _open_call(r: Run, iid: str, tnode: ir.Node, procedure: str, chart: ir.Chart,
               pack: Any, params: Dict[str, Any], *, forked: bool, by: str,
               queue_max: Any = None, extra: Optional[Dict[str, Any]] = None
               ) -> Tuple[Dict[str, Any], Optional[Tuple[Any, Any, Any]]]:
    """Open a call of ``procedure`` from instance ``iid`` (a calling task or
    an ``invoke`` node, docs 2.12 / 2.17.1): the call record, the nested run
    ``<scope>~c<n>`` started from a copy of the run's data, the instance
    waiting ``calling``. Returns the record and, when the callee already
    finished on entry, its ``(status, outcome, value)`` for the caller to
    deliver with :func:`_call_result`."""
    # the session that drives the calling run drives the callee: the
    # driver, or in a session-delegated nested run its assigned child
    driver = acting_session(r.state)
    if not driver and r.state.get("parent"):
        raise FlowError(f"call {procedure!r}: no session drives this nested run yet, "
                        f"so nobody could drive the callee")
    chain = _call_chain(r.state)
    calls = r.state.setdefault("calls", {})
    cid = _next_call_id(r.state)
    sub = call_scope(r.store.scope, cid)
    returns = json.loads(json.dumps(chart.returns or {ir.OUTCOME_OK: {}}))
    rec: Dict[str, Any] = {
        "id": cid, "instance": iid, "node": tnode.id,
        "label": shown_label(r.chart, tnode), "procedure": procedure,
        "with": params, "status": CALL_OPEN, "started": store_mod.utcnow(),
        "finished": None, "nested": {"cwd": str(r.store.cwd), "scope": sub},
        "returns": returns, "source": chart.source,
        "mode": CALL_MODE_FORK if forked else CALL_MODE_INLINE,
        "driver": driver, "by": by,
    }
    if pack is not None:
        rec["pack"] = pack.id
    if queue_max is not None:
        rec["queue_max"] = float(queue_max)
    if extra:
        rec.update(extra)
    if forked:
        # Until the daemon decides, the callee has no driver, so nobody
        # drives it twice. ``queued_ts`` is the FIFO key of the fork pool.
        rec["fork"] = {"status": FORK_QUEUED, "queued_at": store_mod.utcnow(),
                       "queued_ts": r.now}
    member = _live_member_of(r, iid)
    if member:
        rec["member"] = member
    calls[cid] = rec
    frame = r.inst[iid]["frame"]
    frame.pop("call_result", None)
    frame["call"] = cid
    r.inst[iid]["await"] = AW_CALL
    r.emit("call_started", node=tnode.id, instance=iid, call=cid, procedure=procedure,
           scope=sub, params=params, mode=rec["mode"], by=by,
           **({"handle": rec["handle"]} if rec.get("handle") else {}))
    link = {"cwd": str(r.store.cwd), "scope": r.store.scope, "call": cid,
            "run": r.state.get("run_id"), "chain": chain + [procedure],
            **_link_holders(r, iid, waits=not (rec.get("handle") and forked))}
    st = RunStore(str(r.store.cwd), sub)
    data = json.loads(json.dumps(r.state.get("data") or {}, default=str))
    # the called run is created here (claunch-q5pmp; see _open_nested)
    with st.lock(create=True):
        if st.exists():
            _abort_nested({"cwd": str(st.cwd), "scope": sub}, locked=True)
            st.archive()
        elif st.chart_path.exists():
            st.chart_path.unlink()
        child = _new_run(st, chart, params=params, data=data, caps=r.state.get("caps"),
                         driver="" if forked else driver, now=r.now, parent=link)
        done = child.state.get("status") in FINISHED_STATUSES
        if done:
            child.state["delivered"] = True  # applied by the caller, in this lock
        child.save()
        child.after = []
        result = (child.state.get("status"), child.state.get("outcome"),
                  child.state.get("value"))
    return rec, (result if done else None)


def call(procedure: str, node: Optional[str] = None, with_: Optional[Dict[str, Any]] = None,
         *, cwd: Optional[str] = None, scope: Optional[str] = None,
         now: Optional[float] = None, mode: Optional[str] = None,
         roles: Optional[Any] = None, by: str = CALL_BY_AGENT) -> Dict[str, Any]:
    """An active task calls ``procedure`` (doc 2.12): the definition is
    resolved by name from the run's layers now, compiled, and started as a
    nested run ``<scope>~c<n>`` that the driver drives with the flow_* tools.
    The task waits (``calling``) until the callee finishes, then is active
    again with ``call_result`` (outcome, value) in its status entry; it
    reports as usual. The task must list the procedure in ``calls``
    (default deny); one open call per task; no procedure twice in a chain
    and at most :data:`CALL_DEPTH_MAX` frames."""
    procedure = str(procedure or "").strip()
    from . import layers, procpacks
    if not (layers.is_name(procedure) or procpacks.is_qualified(procedure)):
        raise FlowError(f"call {procedure!r}: give a procedure name, not a path")
    if with_ is not None and not isinstance(with_, dict):
        raise FlowError("'with' must be an object of parameter -> value")
    mode = str(mode or CALL_MODE_AUTO)
    if mode not in CALL_MODES:
        raise FlowError(f"call mode {mode!r}: one of {', '.join(CALL_MODES)}")
    if by not in (CALL_BY_AGENT, CALL_BY_USER):
        raise FlowError(f"call by {by!r}: one of {CALL_BY_AGENT}, {CALL_BY_USER}")
    # Resolved before the run lock: compiling and reading the mesh roles
    # (a daemon round trip) must not hold the run.
    # A lookup error is held until the task's own checks ran: a name the
    # task does not declare is refused as such, not as an unknown file.
    st0 = RunStore(cwd, scope)
    chart, pack, load_error = None, None, None
    try:
        chart, pack = _call_target(procedure, str(st0.cwd))
    except FlowError as exc:
        load_error = str(exc)
    except Exception as exc:  # noqa: BLE001 - compile/lookup errors refuse the call
        load_error = f"call {procedure!r}: {exc}"
    is_pack = procpacks.is_qualified(procedure)
    held = _held_for(cwd, scope, chart, pack, roles) if chart is not None else roles
    out: Dict[str, Any] = {}

    def op(r: Run) -> None:
        _require_progress(r)
        _require_no_move_request(r)
        _require_no_preempt(r)
        iid = _find(r, node, (AW_TASK,), "task")
        tnode = r.node_of(iid)
        allowed = tnode.get("calls") or []
        # Allowed: the task's own calls, or any procedure of an installed
        # pack (docs 2.12.1, user decision qa-b9b833c7).
        if procedure not in allowed and not is_pack:
            raise FlowError(
                f"refused: task {shown_label(r.chart, tnode)} may not call {procedure!r} "
                f"(its calls: {', '.join(allowed) or 'none declared'}; a procedure of an "
                f"installed pack is named <pack>:<procedure>)")
        if load_error:
            raise FlowError(load_error)
        why = role_refusal(chart, pack, held)
        if why:
            raise FlowError(f"refused: call {procedure!r}: {why}")
        chain = _call_chain(r.state)
        if procedure in chain:
            raise FlowError(f"refused: recursive call: {' -> '.join(chain + [procedure])}")
        if len(chain) >= CALL_DEPTH_MAX:
            raise FlowError(f"refused: call depth {CALL_DEPTH_MAX} reached "
                            f"({' -> '.join(chain)})")
        if chart.kind != ir.KIND_PROCEDURE:
            raise FlowError(f"call {procedure!r}: {chart.name} is a {chart.kind}, not a "
                            f"procedure (kind: procedure)")
        blocks = [k for k, d in (chart.params or {}).items()
                  if (d or {}).get("type") == "block"]
        if blocks:
            raise FlowError(f"call {procedure!r}: block parameter(s) {', '.join(blocks)} "
                            f"need a call site; a dynamic call has none")
        params = _validate_params(chart, with_)
        # Fork when both ends agree (docs 2.12.2): the caller declares
        # fork_calls and the callee forkable.
        forked = (mode == CALL_MODE_AUTO and bool(tnode.get("fork_calls"))
                  and bool((chart.meta or {}).get("forkable")))
        rec, done = _open_call(r, iid, tnode, procedure, chart, pack, params,
                               forked=forked, by=by, queue_max=tnode.get("queue_max"))
        out.update({"call": rec["id"], "instance": iid, "procedure": procedure,
                    "scope": rec["nested"]["scope"], "mode": rec["mode"]})
        if forked:
            out["fork"] = ("queued: the daemon quick-forks this session to drive the "
                           "callee, or hands it back to you (inline) and says why")
        if done is not None:
            _call_result(r, rec, *done)
    _mutate(cwd, scope, now, op)
    payload = status(cwd=cwd, scope=scope, now=now, tick=False)
    payload["called"] = out
    return payload


def _next_call_id(state: Dict[str, Any]) -> str:
    """The next dynamic call's id. Numbered by ``calls_seq``, not by how many
    records ``calls`` holds: a ``live`` group drops its finished members'
    calls (claunch-z6uif), and a count would hand out an id again -- and with
    it the callee's run slot ``<scope>~c<n>``. A state written before the
    counter starts after the highest ``c<n>`` it holds."""
    seq = state.get("calls_seq")
    if not isinstance(seq, int) or isinstance(seq, bool):
        seq = max((int(k[1:]) for k in (state.get("calls") or {})
                   if isinstance(k, str) and k[:1] == "c" and k[1:].isdigit()), default=0)
    seq += 1
    state["calls_seq"] = seq
    return f"c{seq}"


def _live_member_of(r: Run, iid: str) -> Optional[str]:
    """The innermost member of a ``live`` group that ``iid`` runs in, if any:
    a call made there is dropped from ``calls`` once that member finished."""
    cur = iid
    while cur and cur in r.inst:
        inst = r.inst[cur]
        parent = inst.get("parent")
        if inst.get("role") == "member" and parent in r.inst \
                and _group_counts_live(r.node_of(parent)):
            return cur
        cur = parent
    return None


def _prune_member_calls(r: Run, member: str) -> None:
    """Drop the finished calls a folded ``live`` group member made (the
    journal keeps ``call_started``/``call_returned``). Kept: what
    :func:`_member_call_kept` names."""
    calls = r.state.get("calls") or {}
    gone = []
    for cid, rec in list(calls.items()):
        if not isinstance(rec, dict) or rec.get("member") != member:
            continue
        if _member_call_kept(rec):
            continue
        del calls[cid]
        gone.append(cid)
    if gone:
        r.emit("calls_pruned", member=member, calls=gone)


def _member_call_kept(rec: Dict[str, Any]) -> bool:
    """A call record a folded member leaves in ``calls``: an open call, an
    async one (its handle may still be awaited), one with a masked failure
    and a cancelled fork whose copy is not stopped yet -- the engine, the
    daemon clock (the notification; :func:`fork_stop_requested`) and the
    session rail (daemon/cflow2_web.py's masked list) still read each of
    them. The last leaves once the clock stopped the copy
    (:func:`fork_stopped`)."""
    if rec.get("status") == CALL_OPEN or rec.get("handle"):
        return True
    if rec.get("masked_fail"):
        return True
    return (rec.get("fork") or {}).get("stop") == "requested"


def _member_folded(r: Run, member: str) -> bool:
    """``member`` no longer stands in its group frame's ``members``: its
    ``live`` group folded it (:func:`_group_fold`)."""
    group = (r.inst.get(member) or {}).get("parent")
    frame = (r.inst.get(group) or {}).get("frame") or {}
    return not any(m.get("instance") == member for m in frame.get("members") or [])


def _call_result(r: Run, rec: Dict[str, Any], status_: Optional[str], outcome: Any,
                 value: Any) -> None:
    """A callee run finished: its root outcome/value, checked against the
    procedure's ``returns``, goes back to the calling task, which is active
    again. A result that does not match, or an aborted callee, comes back
    as ``fail`` with the reason; the task decides what to report."""
    if rec.get("status") != CALL_OPEN:
        return
    if status_ == ST_ABORTED:
        outcome, value = ir.OUTCOME_FAIL, {"reason": "the callee run was aborted"}
    else:
        outcome = str(outcome or ir.OUTCOME_FAIL)
        errors = validate_result(rec.get("returns") or {ir.OUTCOME_OK: {}}, outcome, value)
        if errors:
            outcome, value = ir.OUTCOME_FAIL, {
                "reason": f"procedure {rec['procedure']} returned a result that does not "
                          f"match its returns: {'; '.join(errors)}"}
    rec.update({"status": "returned" if status_ == ST_DONE else "failed",
                "finished": store_mod.utcnow(), "outcome": outcome, "value": value})
    r.emit("call_returned", call=rec["id"], node=rec["node"], instance=rec["instance"],
           procedure=rec["procedure"], outcome=outcome)
    if rec.get("by") == CALL_BY_ENGINE:
        _invoke_returned(r, rec, outcome, value)
        return
    inst = r.inst.get(rec["instance"])
    if inst is None or inst.get("await") != AW_CALL or inst["frame"].get("call") != rec["id"]:
        return
    inst["frame"].pop("call", None)
    inst["frame"]["call_result"] = {"call": rec["id"], "procedure": rec["procedure"],
                                    "outcome": outcome, "value": value}
    inst["await"] = AW_TASK


def _set_callee_driver(rec: Dict[str, Any], driver: str) -> None:
    nested = rec.get("nested") or {}
    st = RunStore(nested.get("cwd"), nested.get("scope"))
    with st.lock():
        if not st.exists():
            return
        state = st.load_state()
        state["driver"] = driver or ""
        st.save_state(state)


def fork_calls_pending(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The open fork-mode calls of a run whose fork the daemon still has to
    decide (queued) or watch (running)."""
    return [rec for rec in (state.get("calls") or {}).values()
            if isinstance(rec, dict) and rec.get("status") == CALL_OPEN
            and (rec.get("fork") or {}).get("status") in (FORK_QUEUED, FORK_RUNNING)]


def call_forked(call_id: str, copy: str, *, cwd: Optional[str] = None,
                scope: Optional[str] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """The daemon quick-forked the driver for fork-mode call ``call_id``:
    the copy drives the callee from now on (docs 2.12.2)."""
    out: Dict[str, Any] = {}

    def op(r: Run) -> None:
        rec = (r.state.get("calls") or {}).get(call_id)
        if not rec or rec.get("status") != CALL_OPEN:
            raise FlowError(f"call {call_id}: not open")
        fork = rec.setdefault("fork", {})
        if fork.get("status") != FORK_QUEUED:
            raise FlowError(f"call {call_id}: fork is {fork.get('status')}, not queued")
        fork.update({"status": FORK_RUNNING, "session": copy, "started": store_mod.utcnow(),
                     "started_ts": r.now})
        r.emit("call_forked", call=call_id, node=rec.get("node"), procedure=rec.get("procedure"),
               session=copy)
        out.update(rec)
        _invoke_release(r, rec)
    _mutate(cwd, scope, now, op)
    _set_callee_driver(out, copy)
    return out


def call_fork_fallback(call_id: str, cause: str, *, cwd: Optional[str] = None,
                       scope: Optional[str] = None, now: Optional[float] = None,
                       waited: Optional[float] = None,
                       copy_exited: Optional[bool] = None) -> Dict[str, Any]:
    """Fork-mode call ``call_id`` could not run in a fork (the harness has
    no conversation to copy, the driver is a quick-fork, too little context
    is left, the copy ended or held the callee past its wait cap): it runs
    inline, driven by the calling run's driver, and the fallback is recorded
    where the session card, the header and the notification read it.

    ``waited`` is the seconds the call stood on its fork copy (journaled as
    ``waited_seconds``), and ``copy_exited`` says the copy was seen gone
    before its driver role moved to the calling run (claunch-i4fne)."""
    out: Dict[str, Any] = {}
    extra = {}
    if waited is not None:
        extra["waited_seconds"] = round(float(waited), 1)
    if copy_exited is not None:
        extra["copy_exited"] = bool(copy_exited)

    def op(r: Run) -> None:
        rec = (r.state.get("calls") or {}).get(call_id)
        if not rec or rec.get("status") != CALL_OPEN:
            raise FlowError(f"call {call_id}: not open")
        fork = rec.setdefault("fork", {})
        was = fork.get("session")
        fork.update({"status": FORK_FALLBACK, "cause": str(cause or ""),
                     "at": store_mod.utcnow()})
        rec["mode"] = CALL_MODE_INLINE
        rec["fallback"] = {"cause": str(cause or ""), "at": fork["at"],
                           **({"fork_session": was} if was else {}), **extra}
        if rec.get("handle") and rec.get("instance") == rec.get("owner"):
            # an async invoke already left its node (it forked, or waited in
            # the pool): the driver drives the callee first, where it stands
            # now, and the main path waits for it (d-async-fallback, 4.1)
            rec["preempt"] = True
        r.emit("fallback", cause=f"fork call refused: {cause}", route="inline",
               decision="call", call=call_id, node=rec.get("node"),
               procedure=rec.get("procedure"), **extra)
        out.update(rec)
        out["driver"] = rec.get("driver") or acting_session(r.state)
    _mutate(cwd, scope, now, op)
    _set_callee_driver(out, str(out.get("driver") or ""))
    return out


def fork_call_stopping(call_id: str, cause: str, *, waited: Optional[float] = None,
                       cwd: Optional[str] = None, scope: Optional[str] = None,
                       now: Optional[float] = None) -> Dict[str, Any]:
    """A running fork-mode call holds a live copy that is not finishing (its
    callee wait cap passed, or its callee reports ``driver_mcp_stale``): the
    clock records that it asked the copy to stop, so the fallback can wait
    for the copy's exit before the calling run's driver takes the callee
    over (claunch-i4fne). Idempotent: an existing request is kept."""
    out: Dict[str, Any] = {}

    def op(r: Run) -> None:
        rec = (r.state.get("calls") or {}).get(call_id)
        if not rec or rec.get("status") != CALL_OPEN:
            return
        fork = rec.setdefault("fork", {})
        if fork.get("status") != FORK_RUNNING or fork.get("stopping"):
            return
        entry = {"requested": store_mod.utcnow(), "requested_ts": r.now,
                 "why": str(cause or "")}
        if waited is not None:
            entry["waited_seconds"] = round(float(waited), 1)
        fork["stopping"] = entry
        r.emit("call_fork_stop", call=call_id, node=rec.get("node"),
               procedure=rec.get("procedure"), session=fork.get("session"),
               why=str(cause or ""), **({"waited_seconds": entry["waited_seconds"]}
                                        if "waited_seconds" in entry else {}))
        out.update(fork)
    _mutate(cwd, scope, now, op)
    return out


def fork_call_stop_failed(call_id: str, *, cwd: Optional[str] = None,
                          scope: Optional[str] = None,
                          now: Optional[float] = None) -> Dict[str, Any]:
    """The copy of a running fork-mode call did not stop within the clock's
    grace: recorded once so the driver is told the call is not fallen back
    and the copy has to be killed by hand (claunch-i4fne)."""
    out: Dict[str, Any] = {}

    def op(r: Run) -> None:
        rec = (r.state.get("calls") or {}).get(call_id)
        if not rec or rec.get("status") != CALL_OPEN:
            return
        fork = rec.setdefault("fork", {})
        stop = fork.get("stopping") or {}
        if fork.get("status") != FORK_RUNNING or not stop or stop.get("gave_up"):
            return
        stop["gave_up"] = store_mod.utcnow()
        stop["gave_up_ts"] = r.now
        fork["stopping"] = stop
        r.emit("call_fork_stop_failed", call=call_id, node=rec.get("node"),
               procedure=rec.get("procedure"), session=fork.get("session"),
               why=stop.get("why") or "")
        out.update(fork)
    _mutate(cwd, scope, now, op)
    return out


# -- invoke / await (docs 2.17.1, claunch-az237.11.1) --------------------------


def _invoke_result(rec: Dict[str, Any], outcome: str, value: Any) -> Tuple[str, Any]:
    """The invoke node's own result for its callee's ``(outcome, value)``:
    ``fail: value`` (the default) turns a non-ok callee into ``ok`` with
    ``{ok: false, reason}``; ``fail: raise`` passes the outcome on."""
    if outcome == ir.OUTCOME_OK:
        return outcome, value
    if rec.get("fail") == ir.INVOKE_FAIL_RAISE:
        return outcome, value
    reason = value.get("reason") if isinstance(value, dict) else None
    return ir.OUTCOME_OK, {"ok": False,
                           "reason": str(reason or f"the callee ended {outcome}")}


def _cancel_call(r: Run, rec: Dict[str, Any], why: str) -> None:
    """End an open call without its result: the callee run is aborted with
    the save, a running fork copy is asked to stop (the clock ends it), and
    ``call_cancelled`` is journaled."""
    if rec.get("status") != CALL_OPEN:
        return
    rec["status"] = "cancelled"
    rec["finished"] = store_mod.utcnow()
    r.nested_aborts.append(dict(rec["nested"]))
    fork = rec.get("fork") or {}
    if fork.get("status") == FORK_RUNNING and fork.get("session"):
        fork["stop"] = "requested"
    rec.pop("preempt", None)
    r.emit("call_cancelled", call=rec.get("id"), node=rec.get("node"),
           procedure=rec.get("procedure"), why=why,
           **({"handle": rec["handle"]} if rec.get("handle") else {}))


def _en_invoke(r: Run, iid: str, node: ir.Node) -> None:
    """The engine calls ``procedure`` itself (docs 2.17.1). Synchronous: the
    node waits ``calling`` and ends with the callee's result. ``async``: the
    node ends as soon as the fork stands (or waits in the session's fork
    pool) and leaves the handle with its block; a callee that runs inline --
    a non-forkable procedure, ``mode: inline``, or a fork the daemon
    refuses -- runs here first, like a synchronous call (d-async-fallback)."""
    procedure = str(node.get("procedure") or "")
    handle = node.get("async")
    owner = r.inst[iid].get("parent")
    if not acting_session(r.state) and r.state.get("parent"):
        # a callee whose own call still waits for its fork has no driver
        # yet: the invoke waits for one (the copy, or the driver after a
        # fallback) and starts on the next tick (_tick_time)
        r.inst[iid]["await"] = AW_CALL
        r.inst[iid]["frame"]["no_driver"] = True
        r.emit("waiting", node=node.id, instance=iid, kind="invoke_driver",
               procedure=procedure)
        return

    def refused(reason: str) -> None:
        rec = {"fail": node.get("fail"), "id": None}
        outcome, value = _invoke_result(rec, ir.OUTCOME_FAIL, {"reason": reason})
        r.emit("invoke_refused", node=node.id, instance=iid, procedure=procedure,
               reason=reason)
        if outcome == ir.OUTCOME_OK:
            # passed on as an empty ok: kept so the rail and a notification
            # show it, like a callee's failure (DECISION C)
            refs = r.state.setdefault("invoke_refusals", {})
            rid = f"r{len(refs) + 1}"
            refs[rid] = {"id": rid, "node": node.id, "procedure": procedure,
                         "handle": handle, "finished": store_mod.utcnow(),
                         "masked_fail": {"outcome": ir.OUTCOME_FAIL, "reason": reason,
                                         "at": store_mod.utcnow(), "notified": False}}
        if handle and owner in r.inst:
            r.inst[owner]["frame"].setdefault("handle_results", {})[handle] = {
                "outcome": outcome, "value": value}
            if node.bind and outcome == ir.OUTCOME_OK:
                r.state.setdefault("data", {})[node.bind] = value
            _complete(r, iid, ir.OUTCOME_OK, {"handle": handle, "call": None})
            return
        _complete(r, iid, outcome, value)

    try:
        params_in = _values(r, iid, node.get("with_") or {})
    except expr_mod.ExprError as exc:
        refused(f"invoke {procedure}: with: {exc}")
        return
    try:
        chart, pack = _call_target(procedure, str(r.store.cwd))
        if chart.kind != ir.KIND_PROCEDURE:
            raise FlowError(f"{chart.name} is a {chart.kind}, not a procedure")
        blocks = [k for k, d in (chart.params or {}).items()
                  if (d or {}).get("type") == "block"]
        if blocks:
            raise FlowError(f"block parameter(s) {', '.join(blocks)} need a call site")
        chain = _call_chain(r.state)
        if procedure in chain:
            raise FlowError(f"recursive call: {' -> '.join(chain + [procedure])}")
        if len(chain) >= CALL_DEPTH_MAX:
            raise FlowError(f"call depth {CALL_DEPTH_MAX} reached ({' -> '.join(chain)})")
        if pack is not None or (chart.meta or {}).get("filter_roles"):
            why = role_refusal(chart, pack, _held_for(str(r.store.cwd), r.store.scope,
                                                      chart, pack, None))
            if why:
                raise FlowError(why)
        params = _validate_params(chart, params_in)
    except FlowError as exc:
        refused(f"invoke {procedure}: {exc}")
        return
    except Exception as exc:  # noqa: BLE001 - a lookup or compile error refuses it
        refused(f"invoke {procedure}: {exc}")
        return
    mode = node.get("mode") or "auto"
    forkable = bool((chart.meta or {}).get("forkable"))
    forked = mode in ("auto", "fork") and forkable
    extra: Dict[str, Any] = {"fail": node.get("fail") or ir.INVOKE_FAIL_VALUE}
    if handle:
        extra.update({"handle": handle, "owner": owner})
    try:
        rec, done = _open_call(r, iid, node, procedure, chart, pack, params, forked=forked,
                               by=CALL_BY_ENGINE, queue_max=node.get("queue_max"), extra=extra)
    except FlowError as exc:
        refused(f"invoke {procedure}: {exc}")
        return
    if mode == "fork" and not forkable:
        cause = f"procedure {procedure} is not forkable"
        rec["fallback"] = {"cause": cause, "at": store_mod.utcnow()}
        r.emit("fallback", cause=f"fork call refused: {cause}", route="inline",
               decision="call", call=rec["id"], node=node.id, procedure=procedure)
    if done is not None:
        _call_result(r, rec, *done)


def _invoke_release(r: Run, rec: Dict[str, Any]) -> None:
    """An async invoke whose fork stands (or waits in the fork pool) ends its
    node now: the open call moves to the block, which owns the handle until
    an ``await`` closes it or the block is left (cancelled)."""
    iid = rec.get("instance")
    inst = r.inst.get(iid) if iid else None
    owner = rec.get("owner")
    if not rec.get("handle") or inst is None or inst.get("await") != AW_CALL \
            or inst["frame"].get("call") != rec.get("id") or owner not in r.inst:
        return
    r.inst[owner]["frame"].setdefault("handles", {})[rec["handle"]] = rec["id"]
    rec["instance"] = owner
    inst["frame"].pop("call", None)
    r.emit("invoke_async", node=rec.get("node"), instance=iid, call=rec["id"],
           handle=rec["handle"], fork=(rec.get("fork") or {}).get("status"))
    _complete(r, iid, ir.OUTCOME_OK, {"handle": rec["handle"], "call": rec["id"]})


def _invoke_returned(r: Run, rec: Dict[str, Any], outcome: str, value: Any) -> None:
    """An engine call's callee finished: the invoke node ends with the result
    (synchronous, or async that ran inline) or the handle settles and wakes
    its ``await``."""
    mo, mv = _invoke_result(rec, outcome, value)
    rec["result"] = {"outcome": mo, "value": mv}
    rec.pop("preempt", None)
    if outcome != ir.OUTCOME_OK and rec.get("fail") != ir.INVOKE_FAIL_RAISE:
        # shown on the session rail and sent once as a notification by the
        # clock: an empty ok must not hide the failure (DECISION C)
        rec["masked_fail"] = {"outcome": outcome, "reason": mv.get("reason"),
                              "at": store_mod.utcnow(), "notified": False}
    node = r.chart.node(rec["node"]) if rec.get("node") in r.chart.nodes else None
    iid = rec.get("instance")
    inst = r.inst.get(iid) if iid else None
    if inst is not None and inst.get("await") == AW_CALL \
            and inst["frame"].get("call") == rec.get("id"):
        inst["frame"].pop("call", None)
        if rec.get("handle"):
            owner = rec.get("owner")
            if owner in r.inst:
                r.inst[owner]["frame"].setdefault("handles", {})[rec["handle"]] = rec["id"]
                rec["instance"] = owner
            if node is not None and node.bind and mo == ir.OUTCOME_OK:
                r.state.setdefault("data", {})[node.bind] = mv
                r.emit("bound", node=node.id, instance=iid, var=node.bind)
            _complete(r, iid, ir.OUTCOME_OK, {"handle": rec["handle"], "call": rec["id"]})
            return
        _complete(r, iid, mo, mv)
        return
    if rec.get("handle"):
        if node is not None and node.bind and mo == ir.OUTCOME_OK:
            r.state.setdefault("data", {})[node.bind] = mv
            r.emit("bound", node=node.id, instance=rec.get("owner"), var=node.bind)
        for aid in sorted(r.inst, key=lambda k: int(k.rsplit("@", 1)[1])):
            ainst = r.inst.get(aid)
            if ainst and ainst.get("await") == AW_AWAIT \
                    and ainst.get("parent") == rec.get("owner") \
                    and rec["handle"] in (r.chart.node(ainst["node"]).get("of") or []):
                _await_check(r, aid)


def _handle_result(r: Run, owner: Optional[str], name: str) -> Optional[Dict[str, Any]]:
    """``{outcome, value}`` of a handle once it settled, else None."""
    frame = (r.inst.get(owner) or {}).get("frame") or {} if owner else {}
    early = (frame.get("handle_results") or {}).get(name)
    if early is not None:
        return early
    cid = (frame.get("handles") or {}).get(name)
    rec = (r.state.get("calls") or {}).get(cid) if cid else None
    if rec is None:
        return {"outcome": ir.OUTCOME_FAIL,
                "value": {"reason": f"handle {name} was not started"}}
    if rec.get("status") == CALL_OPEN:
        return None
    if rec.get("result") is not None:
        return rec["result"]
    return {"outcome": "cancelled" if rec.get("status") == "cancelled" else
            str(rec.get("outcome") or ir.OUTCOME_FAIL), "value": rec.get("value")}


def _awaited_by(r: Run, rec: Dict[str, Any]) -> Optional[str]:
    """The await node in the handle's block that names it (None when none
    stands in the chart -- the compiler refuses that, 2.17.1)."""
    owner = rec.get("owner")
    if owner not in r.inst:
        return None
    for child in r.chart.children(r.inst[owner]["node"]):
        cn = r.chart.node(child)
        if cn.type == ir.T_AWAIT and rec.get("handle") in (cn.get("of") or []):
            return cn.id
    return None


def _await_open(r: Run, iid: str) -> List[Dict[str, Any]]:
    """The still open calls behind an await's handles."""
    node = r.node_of(iid)
    owner = r.inst[iid].get("parent")
    frame = (r.inst.get(owner) or {}).get("frame") or {}
    out = []
    for name in node.get("of") or []:
        cid = (frame.get("handles") or {}).get(name)
        rec = (r.state.get("calls") or {}).get(cid) if cid else None
        if rec is not None and rec.get("status") == CALL_OPEN:
            out.append(rec)
    return out


def _await_check(r: Run, iid: str) -> bool:
    """Settle an await whose handles say enough (its ``settle`` set, the same
    rules as ``par``). The handles left open by a decided race/any/quorum
    are cancelled: an await closes every handle it names."""
    inst = r.inst.get(iid)
    if inst is None or inst.get("await") != AW_AWAIT:
        return False
    node = r.node_of(iid)
    owner = inst.get("parent")
    names = list(node.get("of") or [])
    frame = inst["frame"]
    seen: List[str] = frame.setdefault("seen", [])
    results = frame.setdefault("results", {})
    decided = None
    for name in names:
        if name in seen:
            continue
        res = _handle_result(r, owner, name)
        if res is None:
            continue
        seen.append(name)
        results[name] = res
        decided = _settle(str(node.get("settle") or ir.SETTLE_ALL_SETTLED), names, results, name)
        if decided is not None:
            break
    if decided is None:
        return False
    for rec in _await_open(r, iid):
        _cancel_call(r, rec, f"await settled ({node.get('settle')})")
    r.emit("awaited", node=node.id, instance=iid, handles=names, outcome=decided[0])
    _complete(r, iid, decided[0], decided[1])
    return True


def _en_await(r: Run, iid: str, node: ir.Node) -> None:
    inst = r.inst[iid]
    inst["await"] = AW_AWAIT
    if node.get("seconds") is not None:
        inst["frame"]["due"] = r.now + float(node.get("seconds"))
    r.emit("waiting", node=node.id, instance=iid, kind="await", handles=node.get("of"),
           seconds=node.get("seconds"))
    _await_check(r, iid)


def _await_timeout(r: Run, iid: str) -> None:
    node = r.node_of(iid)
    pending = [n for n in node.get("of") or []
               if n not in (r.inst[iid]["frame"].get("seen") or [])]
    for rec in _await_open(r, iid):
        _cancel_call(r, rec, "await timed out")
    _complete(r, iid, ir.OUTCOME_TIMEOUT, {"seconds": node.get("seconds"), "pending": pending})


def call_pool_waiting(call_id: str, why: str, *, cwd: Optional[str] = None,
                      scope: Optional[str] = None, now: Optional[float] = None
                      ) -> Dict[str, Any]:
    """The daemon put fork-mode call ``call_id`` in its session's fork pool
    queue (docs 2.17.1, DECISION A): recorded once on the fork; an async
    invoke's node ends now and the main path goes on while it waits."""
    out: Dict[str, Any] = {}

    def op(r: Run) -> None:
        rec = (r.state.get("calls") or {}).get(call_id)
        if not rec or rec.get("status") != CALL_OPEN:
            raise FlowError(f"call {call_id}: not open")
        fork = rec.setdefault("fork", {})
        if fork.get("status") != FORK_QUEUED:
            raise FlowError(f"call {call_id}: fork is {fork.get('status')}, not queued")
        if fork.get("pool_wait"):
            return
        fork["pool_wait"] = {"since": store_mod.utcnow(), "since_ts": r.now,
                             "why": str(why or "")}
        r.emit("call_pool_wait", call=call_id, node=rec.get("node"),
               procedure=rec.get("procedure"), why=why)
        _invoke_release(r, rec)
        out.update(rec)
    _mutate(cwd, scope, now, op)
    return out


def preempting_call(state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """An async invoke's call that fell back to inline after its node was
    left: the driver drives it before anything else of the run."""
    for rec in (state.get("calls") or {}).values():
        if isinstance(rec, dict) and rec.get("status") == CALL_OPEN and rec.get("preempt"):
            return rec
    return None


def _require_no_preempt(r: Run) -> None:
    rec = preempting_call(r.state)
    if rec is None:
        return
    raise FlowError(
        f"call {rec['id']} ({rec.get('procedure')}, handle {rec.get('handle')!r}) could not "
        f"run in a fork ({(rec.get('fallback') or {}).get('cause')}) and runs inline now: "
        f"drive its run first with scope {rec['nested']['scope']!r} (flow_status / "
        f"flow_report); this run goes on once it ends")


def masked_failures(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Engine calls whose callee failed and whose invoke passed the failure on
    as an empty ``ok`` (``fail: value``), newest last (DECISION C)."""
    out = [rec for coll in ("calls", "invoke_refusals")
           for rec in (state.get(coll) or {}).values()
           if isinstance(rec, dict) and rec.get("masked_fail")]
    return sorted(out, key=lambda rec: str(rec.get("finished") or ""))


def masked_failures_unsent(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [rec for rec in masked_failures(state)
            if not (rec.get("masked_fail") or {}).get("notified")]


def masked_failure_notified(call_id: str, *, cwd: Optional[str] = None,
                            scope: Optional[str] = None, now: Optional[float] = None) -> None:
    """The clock sent the notification of a masked callee failure."""
    def op(r: Run) -> None:
        rec = (r.state.get("calls") or {}).get(call_id) \
            or (r.state.get("invoke_refusals") or {}).get(call_id)
        if rec and rec.get("masked_fail"):
            rec["masked_fail"]["notified"] = True
    _mutate(cwd, scope, now, op)


def fork_stop_requested(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Cancelled calls whose fork copy was asked to stop and is not yet."""
    return [rec for rec in (state.get("calls") or {}).values()
            if isinstance(rec, dict) and rec.get("status") == "cancelled"
            and (rec.get("fork") or {}).get("stop") == "requested"]


def fork_stopped(call_id: str, *, cwd: Optional[str] = None, scope: Optional[str] = None,
                 now: Optional[float] = None) -> None:
    def op(r: Run) -> None:
        calls = r.state.get("calls") or {}
        rec = calls.get(call_id)
        if rec and (rec.get("fork") or {}).get("stop") == "requested":
            rec["fork"]["stop"] = "sent"
            # a folded live member kept the record only for this stop
            member = rec.get("member")
            if member and _member_folded(r, member) and not _member_call_kept(rec):
                del calls[call_id]
                r.emit("calls_pruned", member=member, calls=[call_id])
    _mutate(cwd, scope, now, op)


OPEN_DELEGATION = ("pending", "queued", "running")


def delegate_submit(delegation: str, outcome: Optional[str] = None, value: Any = None,
                    receipt_path: Optional[str] = None, *, cwd: Optional[str] = None,
                    scope: Optional[str] = None, now: Optional[float] = None,
                    session: Optional[str] = None, via: str = VIA_INTERNAL,
                    verify_runner: Optional[VerifyRunner] = None) -> Dict[str, Any]:
    """Submit a delegate's result (directly, or as a receipt file to read).

    ``via`` is who calls: ``internal`` (the daemon's executors) or ``mcp``
    (an agent; ``session`` is its identity). An agent may submit a
    ``subagent`` delegation only as the run's driver and a ``session``
    delegation only as its assigned child session; a nested run's result
    only from the nested run. A receipt is read only from the run's receipts directory or
    ``$CLAUNCH_SCRATCH``.

    An invalid result is refused once with the problems listed (the delegate
    is re-run with them); a second invalid one fails the delegation and the
    node finishes ``fail`` (``delegate_failed``). An ``ok`` result of a flat
    subtree whose tasks declare ``verify`` is accepted only after those
    commands pass; they run in the background (``verifying``) and a failure
    counts as an invalid result.
    """
    job: Dict[str, Any] = {}

    def op(r: Run) -> None:
        _require_live(r)
        if via != VIA_INTERNAL:
            _require_progress(r)
        dels = r.state.get("delegations", {})
        rec = dels.get(delegation)
        if rec is None:
            raise FlowError(f"no delegation {delegation!r} (known: {', '.join(dels) or 'none'})")
        if rec.get("nested"):
            # Only the nested run's own finish (deliver_nested) settles it;
            # a receipt on any door would skip its gates and verify (G1).
            raise FlowError(
                f"delegation {delegation} runs as the nested run {rec['nested']['scope']!r}; "
                f"its result comes only from that run finishing")
        if via == VIA_MCP:
            _check_delegation_authority(r, rec, session or "", "submit")
        if rec["status"] not in OPEN_DELEGATION:
            raise FlowError(f"delegation {delegation} is {rec['status']}; nothing to submit")
        if rec.get("held"):
            raise FlowError(f"delegation {delegation} already has a result, kept until the "
                            f"run's halt is released")
        res_outcome, res_value = outcome, value
        source = "direct"
        if receipt_path:
            path = Path(receipt_path)
            if not path.is_absolute():
                path = r.store.cwd / path
            if not _receipt_ok(r, path):
                raise FlowError(f"receipt {path} refused: a receipt is read only from "
                                f"{r.store.receipts_dir} or this session's $CLAUNCH_SCRATCH")
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise FlowError(f"cannot read receipt {path}: {exc}")
            if isinstance(doc, dict) and "outcome" in doc:
                res_outcome = res_outcome or doc.get("outcome")
                if res_value is None:
                    res_value = doc.get("value")
            elif res_value is None:
                res_value = doc
            source = str(path)
        res_outcome = res_outcome or ir.OUTCOME_OK
        rec["attempts"] = int(rec.get("attempts") or 0) + 1
        errors = validate_result(rec.get("returns") or {ir.OUTCOME_OK: {}}, res_outcome, res_value)
        if errors:
            if _reject(r, rec, errors):
                r.deferred_error = (
                    f"delegation {delegation} result refused: {'; '.join(errors)}. Re-run the "
                    f"delegate once with these problems and submit again; a second invalid "
                    f"result fails the node. Declared returns: {json.dumps(rec.get('returns'))}"
                )
            return
        verifies = _delegation_verifies(r, rec) \
            if res_outcome == ir.OUTCOME_OK and not rec.get("nested") else []
        if verifies:
            token = secrets.token_hex(4)
            total = sum((verify_spec(n) or {}).get("timeout") or 0 for n in verifies)
            rec["verify"] = {"token": token, "started_at": r.now, "timeout": total,
                             "outcome": res_outcome, "value": res_value, "source": source,
                             "before": rec["status"]}
            rec["status"] = "verifying"
            r.emit("verify_started", delegation=delegation, node=rec["node"],
                   tasks=[n.label or n.id for n in verifies], timeout=total)
            job.update(delegation=delegation, tasks=[n.label or n.id for n in verifies])
            st = r.store
            r.after.append(lambda: _launch(_verify_delegation_job, str(st.cwd), st.scope,
                                           delegation, token, verify_runner, now))
            return
        _accept(r, rec, res_outcome, res_value, source)
    _mutate(cwd, scope, now, op)
    payload = status(cwd=cwd, scope=scope, now=now, tick=False)
    if job:
        payload["verifying"] = job
        payload["note"] = (f"delegation {delegation}: the verify of {', '.join(job['tasks'])} "
                           f"runs in the background; the result is accepted when it passes. "
                           f"Call flow_status later")
    return payload


def executor_submit(delegation: str, outcome: Optional[str] = None, value: Any = None, *,
                    receipt_path: Optional[str] = None, cwd: Optional[str] = None,
                    scope: Optional[str] = None, now: Optional[float] = None,
                    verify_runner: Optional[VerifyRunner] = None) -> Dict[str, Any]:
    """The daemon's door for a delegation result (a session child's receipt
    picked up by the clock). Never offered through
    MCP: an agent's submission goes through :func:`delegate_submit` with
    ``via='mcp'`` and its authority checks. A result that arrives while a
    monitor halts the run is kept and applied on resume."""
    return delegate_submit(delegation, outcome, value, receipt_path, cwd=cwd, scope=scope,
                           now=now, via=VIA_INTERNAL, verify_runner=verify_runner)


def _verify_delegation_job(cwd: str, scope: str, did: str, token: str,
                           runner: Optional[VerifyRunner], now: Optional[float]) -> None:
    st = RunStore(cwd, scope)
    results: List[Tuple[ir.Node, Any, Dict[str, Any]]] = []
    try:
        snap = Run.load(st, now)
        rec = (snap.state.get("delegations") or {}).get(did)
        if not rec or rec.get("status") != "verifying" \
                or (rec.get("verify") or {}).get("token") != token:
            return
        iid = rec["instance"]
        for n in _delegation_verifies(snap, rec):
            spec = verify_spec(n) or {"run": "", "timeout": DEFAULT_VERIFY_TIMEOUT}
            try:
                command, env = _verify_prepare(snap, iid, n, spec)
            except FlowError as exc:
                results.append((n, None, {"code": 127, "output": str(exc), "timed_out": False,
                                          "seconds": 0}))
                break
            res = _run_verify(runner, command, str(st.cwd), env, spec["timeout"])
            results.append((n, command, res))
            if res["code"] != 0:
                break
    except StoreError:
        return

    def op(r: Run) -> None:
        rec = (r.state.get("delegations") or {}).get(did)
        if not rec or rec.get("status") != "verifying" \
                or (rec.get("verify") or {}).get("token") != token:
            return
        v = rec.pop("verify")
        rec["status"] = v.get("before") or "pending"
        errors = []
        for n, command, res in results:
            fields = dict(node=n.id, delegation=did, command=command, exit=res["code"],
                          seconds=res["seconds"])
            if res["code"] != 0:
                tail = _tail(res["output"])
                r.emit("verify_failed", tail=tail, timed_out=res["timed_out"] or None, **fields)
                errors.append(f"verify of task {n.label or n.id} failed "
                              f"({'timed out' if res['timed_out'] else 'exit ' + str(res['code'])}"
                              f"): {tail[-1500:]}")
            else:
                r.emit("verify_passed", **fields)
        if errors:
            _reject(r, rec, errors)
            return
        _accept(r, rec, v["outcome"], v.get("value"), v.get("source") or "direct")
    try:
        _mutate(cwd, scope, now, op)
    except (FlowError, StoreError):
        pass


def _reject(r: Run, rec: Dict[str, Any], errors: List[str]) -> bool:
    """Record an invalid attempt (``rec['attempts']`` already counts it).

    The first one is refused for a re-run (True); the second fails the
    delegation and the node finishes ``fail`` (False)."""
    did = rec["id"]
    rec.setdefault("errors", []).append(errors)
    if int(rec.get("attempts") or 0) < 2:
        r.emit("delegate_failed", delegation=did, node=rec["node"], errors=errors, retry=True)
        return True
    rec["status"] = "failed"
    rec["finished"] = store_mod.utcnow()
    r.emit("delegate_failed", delegation=did, node=rec["node"], errors=errors)
    _complete(r, rec["instance"], ir.OUTCOME_FAIL, {"reason": "delegate result invalid twice",
                                                    "errors": errors})
    return False


def _open_delegation(r: Run, delegation: str) -> Dict[str, Any]:
    dels = r.state.get("delegations", {})
    rec = dels.get(delegation)
    if rec is None:
        raise FlowError(f"no delegation {delegation!r} (known: {', '.join(dels) or 'none'})")
    if rec["status"] not in OPEN_DELEGATION:
        raise FlowError(f"delegation {delegation} is {rec['status']}; nothing to do")
    return rec


def delegate_reject(delegation: str, errors: List[str], *, cwd: Optional[str] = None,
                    scope: Optional[str] = None, now: Optional[float] = None) -> bool:
    """An executor's attempt produced no valid result (nothing extractable, or
    a value that fails ``returns``). Counted exactly like an invalid
    :func:`delegate_submit`: True means "re-run once with these errors",
    False means the delegation failed and the node finished ``fail``."""
    out: Dict[str, bool] = {}

    def op(r: Run) -> None:
        _require_live(r)
        rec = _open_delegation(r, delegation)
        rec["attempts"] = int(rec.get("attempts") or 0) + 1
        out["retry"] = _reject(r, rec, list(errors) or ["no result"])
    _mutate(cwd, scope, now, op)
    return out.get("retry", False)


def delegate_fail(delegation: str, reason: str, *, outcome: str = ir.OUTCOME_FAIL,
                  detail: Optional[Dict[str, Any]] = None, cwd: Optional[str] = None,
                  scope: Optional[str] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """End an open delegation without a result: ``timeout`` (budget.seconds
    ran out) or ``fail`` (the executor is gone). Journaled as
    ``delegate_failed`` with the reason; the node finishes with ``outcome``."""
    def op(r: Run) -> None:
        _require_live(r)
        rec = _open_delegation(r, delegation)
        rec["status"] = "timeout" if outcome == ir.OUTCOME_TIMEOUT else "failed"
        rec["finished"] = store_mod.utcnow()
        rec.setdefault("errors", []).append([reason])
        r.emit("delegate_failed", delegation=delegation, node=rec["node"], reason=reason,
               outcome=outcome)
        value = {"reason": reason}
        value.update(detail or {})
        if rec.get("nested"):
            r.nested_aborts.append(dict(rec["nested"]))
        _complete(r, rec["instance"], outcome, value)
    _mutate(cwd, scope, now, op)
    return status(cwd=cwd, scope=scope, now=now, tick=False)


def delegate_update(delegation: str, *, expect: Optional[Tuple[str, ...]] = None,
                    event: Optional[Dict[str, Any]] = None, cwd: Optional[str] = None,
                    scope: Optional[str] = None, now: Optional[float] = None,
                    **fields: Any) -> bool:
    """Set fields on an open delegation record (an executor claiming it,
    the child session it runs in). With ``expect`` this is a compare-and-set
    on the status: False (nothing written) when the record moved on."""
    out = {"ok": False}

    def op(r: Run) -> None:
        if r.status not in LIVE_STATUSES:
            return
        rec = r.state.get("delegations", {}).get(delegation)
        if rec is None or rec["status"] not in OPEN_DELEGATION:
            return
        if expect is not None and rec["status"] not in expect:
            return
        rec.update(fields)
        if event:
            ev = dict(event)
            r.emit(ev.pop("event"), delegation=delegation, node=rec["node"], **ev)
        out["ok"] = True
    _mutate(cwd, scope, now, op)
    return out["ok"]


def delegate_child_ended(delegation: str, *, cwd: Optional[str] = None,
                         scope: Optional[str] = None, now: Optional[float] = None,
                         **fields: Any) -> bool:
    """Mark the child session of a cancelled delegation as dealt with
    (``child_ended`` plus ``fields``), in a run of any status -- an aborted
    run cancels its delegations as it ends. A compare-and-set: False when
    the record is not cancelled, has no child, or was marked already, so
    the caller that gets True is the one that ends the child (claunch-dm09i.4)."""
    out = {"ok": False}

    def op(r: Run) -> None:
        rec = r.state.get("delegations", {}).get(delegation)
        if rec is None or rec.get("status") != "cancelled" or not rec.get("child"):
            return
        if rec.get("child_ended"):
            return
        rec["child_ended"] = store_mod.utcnow()
        rec.update(fields)
        out["ok"] = True
    _mutate(cwd, scope, now, op)
    return out["ok"]


def delegate_reroute(delegation: str, cause: str, *, cwd: Optional[str] = None,
                     scope: Optional[str] = None, now: Optional[float] = None) -> str:
    """The executor a delegation got cannot run it after all (spawn policy
    refused a session, no owning session to take a profile from): move it to
    the next executor of the node's preference list whose capabilities hold,
    journaled as ``fallback``. ``inline`` expands the subtree in place.
    Returns the new executor."""
    out = {"executor": ir.EXEC_INLINE}

    def op(r: Run) -> None:
        _require_live(r)
        rec = _open_delegation(r, delegation)
        node = r.chart.node(rec["node"])
        flat = bool(rec.get("flat", True))
        prefs = list(node.executor or [])
        old = rec["executor"]
        if old in prefs:
            rest = prefs[prefs.index(old) + 1:]
        else:
            # A removed executor (an old run's record) is no longer in the
            # node's list: every executor the node still names comes next.
            rest = prefs if old in ir.REMOVED_EXECUTORS else []
        nxt = ir.EXEC_INLINE
        if caps_mod is not None:
            try:
                nxt = caps_mod.choose_executor(rest, r.caps, needs=node.needs or [],
                                               flat=flat).executor
            except TypeError:
                nxt = caps_mod.choose_executor(rest, r.caps, needs=node.needs or []).executor
        if nxt in executors.DISPATCHED and not executors.available(str(r.store.cwd)):
            nxt = _next_undispatched(node, nxt, r.caps, flat)
        out["executor"] = nxt
        iid = rec["instance"]
        r.emit("fallback", node=node.id, instance=iid, delegation=delegation, cause=cause,
               route=f"{old} -> {nxt}", decision="executor")
        if nxt == ir.EXEC_INLINE:
            rec["status"] = "rerouted"
            rec["finished"] = store_mod.utcnow()
            if rec.get("nested"):
                r.nested_aborts.append(dict(rec["nested"]))
            r.inst[iid]["await"] = None
            r.inst[iid]["frame"].pop("delegation", None)
            _ENTER[node.type](r, iid, node)
            return
        plan = _plan(_with_executor(node, nxt), r.caps, flat)
        rec.update({"executor": nxt, "route": plan.to_dict(), "started_at": r.now,
                    "status": "pending" if nxt == ir.EXEC_SUBAGENT else "queued",
                    "child": None, "runner": None, "assignee": None})
        r.emit("delegate_started", node=node.id, instance=iid, delegation=delegation,
               executor=nxt, route=nxt, rerouted_from=old)
        if rec.get("nested") and nxt == ir.EXEC_SUBAGENT:
            # the nested run's driver becomes the delegating run's driver
            try:
                nst = RunStore(rec["nested"]["cwd"], rec["nested"]["scope"])
                with nst.lock():
                    ns = nst.load_state()
                    ns["driver"] = driver_of(r.state)
                    nst.save_state(ns)
            except (StoreError, OSError):
                pass
        if nxt in executors.DISPATCHED:
            executors.dispatch(rec, r)
    _mutate(cwd, scope, now, op)
    return out["executor"]


def set_input(name: str, value: Any, *, session: str = "", caller: str = CALLER_AGENT,
              cwd: Optional[str] = None, scope: Optional[str] = None,
              now: Optional[float] = None, catalog: Any = None,
              agent: str = "") -> Dict[str, Any]:
    """Write a started run's start input ``name`` (docs/cflow-v2.md 2.6):
    ``data.inputs.<name>`` takes ``value``, checked by :func:`.inputs.settle`
    with the start's type, enum and constraint checks.

    ``caller`` agent (``flow_input``, ``claunch cflow2 input``): the input's
    ``set_by`` names ``agent``, it is still empty, and only the run's driver
    writes (:func:`may_drive`). ``caller`` user (``claunch cflow2 input
    --user``, ``POST /api/cflow2/input``): a person changes an input whose
    ``set_by`` names ``user``, whatever it holds (claunch-umq1f). Journal
    ``input_set {name, value, by, was}``. Returns the status payload.

    ``catalog`` checks an input with ``options:`` (:mod:`.inputs`); without
    one it is checked as a plain string.

    ``agent`` is the managed session a ``user`` write declares it comes from
    (the ``X-Claunch-Actor`` or ``X-Claunch-Session`` header of
    ``POST /api/cflow2/input``, read by ``actors.for_request``; the
    ``CLAUNCH_SESSION`` of the shell running ``claunch cflow2 input --user``).
    An input whose ``set_by`` names ``user`` alone is refused to it unless it
    is the driver's parent, the one session that may answer this run's person
    gates (:func:`gate_authority`) -- claunch-yunqs. Every other input keeps
    the ``user`` path for any caller. The check reads a declaration, not a
    proof: a caller that clears ``CLAUNCH_SESSION`` or sends no header is
    taken for the person, like the daemon restart gate (AGENTS.md)."""
    from . import inputs as inputs_mod

    session = str(session or "").strip()
    agent = str(agent or "").strip()
    person = caller == CALLER_USER

    def op(r: Run) -> None:
        # a person may change an input of a halted run (it moves nothing)
        _require_live(r) if person else _require_progress(r)
        if not person and not may_drive(r.state, session):
            raise FlowError(f"run {r.state.get('run_id')} is driven by "
                            f"{driver_of(r.state) or 'no session'}; "
                            f"{session or 'an unmanaged caller'} may not write its inputs")
        meta = r.chart.meta or {}
        decl = (meta.get("inputs") or {}).get(name)
        if (person and agent and inputs_mod.user_only(decl)
                and gate_authority(r.state, agent) != CALLER_PARENT):
            raise FlowError(f"input not written: {name!r} is set by a person only "
                            f"(set_by: [user]), and this request comes from session "
                            f"{agent}. Change it from the web UI or a terminal outside "
                            f"the managed sessions")
        data = r.state.setdefault("data", {})
        current = dict(data.get("inputs") or {})
        setter = inputs_mod.SETTER_USER if person else inputs_mod.SETTER_AGENT
        try:
            got = inputs_mod.settle(meta.get("inputs") or {}, current, name, value,
                                    setter, meta.get("input_constraints"), catalog)
        except inputs_mod.InputsError as exc:
            raise FlowError(f"input not written: {exc}") from None
        was = current.get(name)
        before = copy.deepcopy(data)
        current[name] = got
        # inputs whose lock the write makes hold take the value it holds them at
        locks = inputs_mod.forced(meta.get("inputs") or {}, current)
        current.update(locks)
        data["inputs"] = current
        by = CALLER_USER if person else (session or "unmanaged")
        r.emit("input_set", name=name, value=got, by=by)
        r.events[-1]["was"] = was  # kept when empty: what the write replaced
        for lname, lvalue in locks.items():
            r.emit("input_set", name=lname, value=lvalue, by=BY_LOCK)
            r.events[-1]["was"] = before.get("inputs", {}).get(lname)
        if person:
            _person_acted(r)
            # the round of a person's write: a round_reset input keeps it
            # into the next round (_round_reset_inputs)
            rnd = current_round(r.state, r.chart)
            r.state.setdefault("input_writes", {})[name] = rnd if rnd is not None else 1
        # what the change turns on or off and which open tasks read it
        # (claunch-cetzf.1); the nudge carries it as a block
        open_tasks = [(iid, inst["node"]) for iid, inst in r.inst.items()
                      if inst.get("await") == AW_TASK]
        found = inputs_mod.impact(r.chart, name, before, data, open_tasks)
        impact_box.append(found)
        if found["rules"] or found["tasks"]:
            r.emit("input_impact", name=name, rules=found["rules"], tasks=found["tasks"])
    impact_box: List[Dict[str, Any]] = []
    _mutate(cwd, scope, now, op)
    out = status(cwd=cwd, scope=scope, now=now, tick=False)
    if impact_box:
        out["input_impact"] = impact_box[-1]
    return out


def mesh_of(state: Dict[str, Any]) -> str:
    """The mesh a run's asks are routed in (``state.mesh``); empty when the
    run named none and the roster decides at each ask."""
    return str(state.get("mesh") or "").strip()


def set_mesh(mesh: str, *, session: str = "", caller: str = CALLER_AGENT,
             cwd: Optional[str] = None, scope: Optional[str] = None,
             now: Optional[float] = None) -> Dict[str, Any]:
    """Name the mesh this run's asks are routed in (claunch-5itbf).

    The driver needs it when it is in several team meshes and the roster
    cannot choose (``responders.Pool.ambiguous``). Asks that are still
    routing pick it up at their next routing; an ask already put to someone
    keeps the mesh it went out in. Only the run's driver (or a person,
    ``caller`` user) writes it. Empty clears it. Journal ``mesh_set {mesh,
    was, by}``. Returns the status payload."""
    name = str(mesh or "").strip()
    session = str(session or "").strip()

    def op(r: Run) -> None:
        if caller != CALLER_USER and not may_drive(r.state, session):
            raise FlowError(f"run {r.state.get('run_id')} is driven by "
                            f"{driver_of(r.state) or 'no session'}; "
                            f"{session or 'an unmanaged caller'} may not name its mesh")
        was = mesh_of(r.state)
        r.state["mesh"] = name
        for rec in (r.state.get("asks") or {}).values():
            if rec.get("status") == "open" and rec.get("resolution") == RES_ROUTING:
                rec["mesh"] = name
                rec["retry_at"] = None
        r.emit("mesh_set", mesh=name or None, was=was or None,
               by=session or ("user" if caller == CALLER_USER else "unmanaged"))
    _mutate(cwd, scope, now, op)
    return status(cwd=cwd, scope=scope, now=now, tick=False)


def note(event: str, *, cwd: Optional[str] = None, scope: Optional[str] = None,
         **fields: Any) -> None:
    """Append one journal event to a run (an executor's own observation:
    a ``fallback`` taken while extracting a result, a ``monitor_violation``
    found by a porcelain check). Taken under the run lock like any write."""
    st = RunStore(cwd, scope)
    rec = {"ts": store_mod.utcnow(), "event": event}
    rec.update({k: v for k, v in fields.items() if v is not None})
    with st.lock():
        st.append([rec])


def delegate_brief(delegation: Optional[str] = None, *, cwd: Optional[str] = None,
                   scope: Optional[str] = None, session: Optional[str] = None,
                   via: str = VIA_INTERNAL) -> Dict[str, Any]:
    st = RunStore(cwd, scope)
    r = Run.load(st)
    dels = r.state.get("delegations", {})
    open_ids = [d for d, rec in dels.items() if rec["status"] in OPEN_DELEGATION]
    if not delegation:
        if len(open_ids) != 1:
            raise FlowError(f"name a delegation (open: {', '.join(open_ids) or 'none'})")
        delegation = open_ids[0]
    if delegation not in dels:
        raise FlowError(f"no delegation {delegation!r} (known: {', '.join(dels) or 'none'})")
    if via == VIA_MCP:
        _check_delegation_authority(r, dels[delegation], session or "", "brief")
    return brief(r, delegation)


def _clear_limit(r: Run, iid: str) -> None:
    """Take one instance off a limit hold: its await and its card."""
    r.inst[iid]["await"] = None
    r.inst[iid]["frame"].pop("release_at", None)
    r.state["approvals"] = [a for a in r.state.get("approvals", [])
                            if a.get("instance") != iid]


def self_extend_loop(node: Optional[str] = None, *, reason: Optional[str] = None,
                     runner: Optional[ProbeRunner] = None,
                     cwd: Optional[str] = None, scope: Optional[str] = None,
                     now: Optional[float] = None) -> Dict[str, Any]:
    """Answer a ``loop_limit`` as the run's driver, one iteration, and only
    when the loop's ``self_answer`` check passes (claunch-9poqc).

    A loop that declares ``self_answer: {probe, describe}`` names a fact that
    ends its wait -- for ``improv-worker-v2``'s ``await`` loop, "my tip is in
    the integration target". The daemon's own re-nudge may be the only clock
    that was watching, and it can be hours late: a merge announced by a mesh
    message or by a daemon notice wakes the driver's turn, and this is how
    that turn moves the run on. The driver writes no verdict of its own: the
    probe is run first, and a non-zero exit leaves the hold exactly where it
    was, so a person still owns a limit the machine has not answered
    ("머지 확인전 자체 미리 승인 금지").

    A loop without ``self_answer`` is a person's: refused here with the path
    a person answers by (:func:`extend_loop`)."""
    if not str(reason or "").strip():
        raise FlowError("say why in 'reason': the journal keeps it, and a self-answered "
                        "limit without a stated reason cannot be reviewed")
    st = RunStore(cwd, scope)
    snap = Run.load(st)
    iid = _find(snap, node, (AW_LIMIT,), "loop limit",
                pred=lambda i: not snap.inst[i]["frame"].get("visit_limit"))
    n = snap.node_of(iid)
    gate = n.get("self_answer") or {}
    if not gate.get("probe"):
        raise FlowError(
            f"{shown_label(snap.chart, n) or n.id} declares no self_answer: its loop limit is "
            f"a person's to answer ('claunch cflow2 extend {iid} --by 1')")
    ok, output = _probe_ok(_run_probe(snap, iid, runner or default_probe_runner,
                                      gate.get("probe")))
    if not ok:
        raise FlowError(
            f"{shown_label(snap.chart, n) or n.id} stays at its limit: the self_answer check "
            f"did not pass ({str(output or '').strip()[-400:] or 'no output'}). The wait is "
            f"not over; a person may still extend it ('claunch cflow2 extend')")

    def op(r: Run) -> None:
        _require_progress(r)
        _require_no_move_request(r)
        held = _find(r, node, (AW_LIMIT,), "loop limit",
                     pred=lambda i: not r.inst[i]["frame"].get("visit_limit"))
        if held != iid:
            raise FlowError(f"the loop limit moved from {iid} to {held} while the check ran")
        conf = r.node_of(held)
        frame = r.inst[held]["frame"]
        _clear_limit(r, held)
        frame["extra"] = int(frame.get("extra") or 0) + 1
        r.emit("selected", node=conf.id, instance=held, option="extend", by=1,
               kind=HOLD_LOOP, by_self=True, reason=reason, check=gate.get("describe") or "")
        if frame.get("phase") == "limit_par":
            if len(frame["items"]) > _loop_max(r, held):
                _loop_limit(r, held)
                return
            _foreach_par_start(r, held)
        elif frame["iter"] == 0:
            _loop_iterate(r, held)
        else:
            _loop_between(r, held)
    _mutate(cwd, scope, now, op)
    return status(cwd=cwd, scope=scope, now=now, tick=False)


def extend_loop(node: Optional[str] = None, by: int = 1, *, stop: bool = False,
                reset: bool = False, release: bool = False, cwd: Optional[str] = None,
                scope: Optional[str] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """Answer a ``loop_limit``: allow ``by`` more iterations, ``reset`` the
    count (the loop gets its full ``max`` again and earlier extensions are
    dropped; ``by`` is ignored), ``stop`` the loop (it finishes ``fail``), or
    ``release`` it -- only for a loop that declares ``limit_hold.release``
    (claunch-1ltj1): the input is written false and the loop finishes ``ok``.
    Reset keeps the loop's place: a foreach goes on with its next item, a
    retry's ``attempt`` keeps counting, collected values stay."""
    def op(r: Run) -> None:
        _require_progress(r)
        if stop and reset:
            raise FlowError("reset or stop, not both")
        if release and (stop or reset):
            raise FlowError("release, reset and stop are separate answers; give one")
        iid = _find(r, node, (AW_LIMIT,), "loop limit",
                    pred=lambda i: not r.inst[i]["frame"].get("visit_limit"))
        if release:
            _person_acted(r)
            _loop_release(r, iid, CALLER_USER)
            return
        n = r.node_of(iid)
        frame = r.inst[iid]["frame"]
        if reset and _loop_count(frame) < 1:
            # A parallel foreach stops before any iteration because it has
            # more items than max; a reset there would stop again at once.
            raise FlowError("no iterations to reset: extend the loop (or stop it)")
        if not stop and not reset and by < 1:
            raise FlowError("extend by at least 1 (or stop the loop)")
        _clear_limit(r, iid)
        if stop:
            r.emit("selected", node=n.id, instance=iid, option="stop", kind=HOLD_LOOP)
            _complete(r, iid, ir.OUTCOME_FAIL, {"reason": "loop_limit", "iterations": frame["iter"]})
            return
        if reset:
            reset_from = _loop_count(frame)
            frame["base"] = int(frame.get("iter") or 0)
            frame["extra"] = 0
            r.emit("selected", node=n.id, instance=iid, option="reset", count=reset_from,
                   kind=HOLD_LOOP)
        else:
            frame["extra"] = int(frame.get("extra") or 0) + int(by)
            r.emit("selected", node=n.id, instance=iid, option="extend", by=by, kind=HOLD_LOOP)
        if frame.get("phase") == "limit_par":
            if len(frame["items"]) > _loop_max(r, iid):
                _loop_limit(r, iid)
                return
            _foreach_par_start(r, iid)
        elif frame["iter"] == 0:
            _loop_iterate(r, iid)
        else:
            _loop_between(r, iid)
    _mutate(cwd, scope, now, op)
    return status(cwd=cwd, scope=scope, now=now, tick=False)


def extend_visits(node: Optional[str] = None, by: int = 1, *, stop: bool = False,
                  release: bool = False,
                  cwd: Optional[str] = None, scope: Optional[str] = None,
                  now: Optional[float] = None) -> Dict[str, Any]:
    """Answer a ``visit_limit``: allow the node ``by`` more visits over the
    run (its parked instance then starts), ``stop`` it (the instance
    finishes ``fail``), or ``release`` it -- only for a loop body whose loop
    declares ``visit_hold.release`` (claunch-fb1ej): the input is written
    false and the body finishes ``ok`` unrun, so the loop ends normally."""
    if stop and release:
        raise FlowError("stop and release are two answers; give one")

    def op(r: Run) -> None:
        _require_progress(r)
        iid = _find(r, node, (AW_LIMIT,), "visit limit",
                    pred=lambda i: bool(r.inst[i]["frame"].get("visit_limit")))
        if release:
            _person_acted(r)
            _visit_release(r, iid, CALLER_USER)
            return
        n = r.node_of(iid)
        key = node_key(n)
        if not stop and by < 1:
            raise FlowError("extend by at least 1 (or stop)")
        inst = r.inst[iid]
        inst["await"] = None
        inst["frame"].pop("visit_limit", None)
        inst["frame"].pop("release_at", None)
        r.state["approvals"] = [a for a in r.state.get("approvals", [])
                                if a.get("instance") != iid]
        if stop:
            r.emit("selected", node=n.id, instance=iid, option="stop", kind=HOLD_VISIT)
            _complete(r, iid, ir.OUTCOME_FAIL,
                      {"reason": "visit_limit", "visits": r.state["visits"].get(key)})
            return
        extra = r.state.setdefault("visit_extra", {})
        extra[key] = int(extra.get(key) or 0) + int(by)
        r.emit("selected", node=n.id, instance=iid, option="extend", by=by, kind=HOLD_VISIT)
        _enter_body(r, iid, n)
    _mutate(cwd, scope, now, op)
    return status(cwd=cwd, scope=scope, now=now, tick=False)


def _abort(r: Run, reason: str) -> None:
    for iid in list(r.inst):
        if iid in r.inst and r.inst[iid].get("parent") is None:
            _drop(r, iid, "aborted")
    for rec in r.state.get("delegations", {}).values():
        if rec["status"] in OPEN_DELEGATION + ("verifying",):
            rec["status"] = "cancelled"
            if rec.get("nested"):
                r.nested_aborts.append(dict(rec["nested"]))
    r.state.update({"status": ST_ABORTED, "reason": reason, "approvals": [],
                    "finished": store_mod.utcnow()})
    r.emit("aborted", reason=reason)
    _reset_at(r, None)


def abort(reason: str, *, cwd: Optional[str] = None, scope: Optional[str] = None,
          now: Optional[float] = None) -> Dict[str, Any]:
    def op(r: Run) -> None:
        _require_live(r)
        _abort(r, reason or "aborted")
    _mutate(cwd, scope, now, op)
    return status(cwd=cwd, scope=scope, now=now, tick=False)


#: The node ids whose open ask an ending session may close. They are the two
#: questions improv-worker-v2 asks about ending a round (:mod:`...workflows`):
#: the first one, and the release question after auto-release. An ask on any
#: other node is somebody's real question -- closing it here would be the
#: daemon deciding work that was never decided.
EXIT_GATE_NODES = ("end-decision", "release-decision")


def _exit_gate_name(rec: Dict[str, Any]) -> str:
    """The end gate an ask record sits on, or ``""``.

    The record's ``node`` is the IR id and ``label`` the display path of the
    instance that holds the question; both carry the call chain (``settle/
    end-decision``, ``end-decision.call/ask-pose``). The gate is a component
    anywhere in that chain -- the ask itself lives in the library's ask-pose,
    one level below the call that names the gate.
    """
    for key in ("label", "node"):
        value = str(rec.get(key) or "")
        parts = [piece for chunk in value.split("/") for piece in chunk.split(".")]
        for name in EXIT_GATE_NODES:
            if name in parts:
                return name
    return ""


def end_on_session_exit(*, cwd: Optional[str] = None, scope: Optional[str] = None,
                        by: str = "session-exit",
                        now: Optional[float] = None) -> Dict[str, Any]:
    """Finish a run whose session ended while it asked whether to end.

    The last question of a round is answered either way: the person picks an
    option in the dashboard, or they end the session with the run still
    standing at the question. Without this the second answer left the run at
    ``waiting_approval`` for good -- no terminal left to answer it and no
    record that anything had ended -- while the first wrote a done run and an
    ending block. They are the same decision, so they leave the same state:
    the open ask is closed as cancelled, the run finishes ``ok`` with a value
    naming the session that ended it, and the journal says who did it.

    Only the asks :data:`EXIT_GATE_NODES` names qualify. A halted run, a run
    waiting on anything else, or one already finished is left alone; the
    returned ``why`` says which. ``finished`` is False in every such case, so
    the caller can tell "nothing to do" from "done".

    The caller is the daemon, on the session's exit (:mod:`.daemon.cflow2_clock`),
    and it is the one place a run moves without its driver or a person: the
    driver is gone, and the person's ending is the very act being recorded.
    """
    out: Dict[str, Any] = {"finished": False, "why": "", "run": None, "ask": None}

    def op(r: Run) -> None:
        out["run"] = r.state.get("run_id")
        if _halted(r):
            out["why"] = "the run is halted"
            return
        open_asks = [rec for rec in (r.state.get("asks") or {}).values()
                     if rec.get("status") == "open"]
        if len(open_asks) != 1:
            out["why"] = f"no single open ask to close ({len(open_asks)} open)"
            return
        rec = open_asks[0]
        gate = _exit_gate_name(rec)
        if not gate:
            out["why"] = f"{rec.get('id')} on {rec.get('node')} is not an end gate"
            return
        rec["status"] = "cancelled"
        rec["closed"] = store_mod.utcnow()
        _withdraw(r, rec, by)
        out["finished"] = True
        out["ask"] = rec["id"]
        out["why"] = f"{rec['id']} closed; run finished by {by}"
        _finish_run(r, ir.OUTCOME_OK,
                    {"decision": by, "ask": rec["id"], "node": gate},
                    how=by)

    _mutate(cwd, scope, now, op)
    return out


def archive(*, cwd: Optional[str] = None, scope: Optional[str] = None) -> Dict[str, Any]:
    """Move a finished run out of its slot into the archive, leaving the slot
    idle (a start would do the same first). A live run is refused: abort it
    first, so ending a run and clearing its record stay two decisions."""
    st = RunStore(cwd, scope)
    with st.lock():
        if not st.exists():
            raise FlowError(f"no cflow2 run in {st.dir}")
        state = st.load_state()
        if state.get("status") not in FINISHED_STATUSES:
            raise FlowError(f"run {state.get('run_id')} is {state.get('status')}; abort it "
                            f"before archiving")
        target = st.archive(state.get("run_id"))
    return {"status": "idle", "archived": str(target), "run": state.get("run_id"),
            "workflow": state.get("workflow")}


# -- a person's forced move (docs 2.11) ------------------------------------------


def _force_target_id(chart: ir.Chart, ref: str) -> str:
    """The node a move names (id or label) among the ``force_target`` nodes."""
    marked = [n for n in chart.nodes.values() if n.get(ir.FORCE_TARGET)]
    hits = [n for n in marked if ref in (n.id, n.label)]
    if len(hits) == 1:
        return hits[0].id
    if len(hits) > 1:
        raise FlowError(f"{ref!r} names several force targets ({', '.join(n.id for n in hits)}); "
                        f"give the node id")
    known = ", ".join(n.label or n.id for n in marked) or "none -- the definition marks no node"
    if any(ref in (n.id, n.label) for n in chart.nodes.values()):
        raise FlowError(f"{ref!r} is not a force target (the definition's '{ir.FORCE_TARGET}: "
                        f"true' nodes: {known})")
    raise FlowError(f"no node {ref!r} (force targets: {known})")


def _seat(r: Run, iid: str, node: ir.Node, slot: Dict[str, Any],
          reason: Optional[str] = None, by: str = CALLER_USER) -> Optional[Dict[str, Any]]:
    """Point instance ``iid`` at the child ``slot`` names, as if it had
    reached that child on its own: the frame field that tracks the child, any
    hold of its own released. Returns the environment the child is entered
    with (what the combinator would have given it), or ``None``.

    A choice seated this way records the move's ``reason`` and ``by`` as its
    option's, the way ``_take_option`` does: an ask the move opens under it
    shows why it was reached (``_ask_because``), and a reason an earlier pick
    of another option left on the frame does not stand next to the new
    option (claunch-hvyof)."""
    inst = r.inst[iid]
    frame = inst["frame"]
    inst["await"] = None
    r.state["approvals"] = [a for a in r.state.get("approvals") or []
                            if a.get("instance") != iid]
    frame.pop("on", None)
    env: Optional[Dict[str, Any]] = None
    t = node.type
    if t == ir.T_SEQ:
        frame["idx"] = slot["idx"]
        if node.get("pass_prev"):
            env = {"prev": None}
    elif t == ir.T_COND:
        frame["branch"] = slot["branch"]
    elif t == ir.T_CHOOSE:
        frame["option"] = slot["option"]
        frame["option_reason"] = reason
        frame["option_by"] = by
    elif t == ir.T_LOOP:
        if not frame.get("iter"):
            frame.update({"iter": 1, "base": 0, "values": [], "extra": 0, "last": None})
            if node.get("rounds") is True:
                # a new instance of the round loop is a new round of the run,
                # not round 1 again (claunch-t9m6j.1)
                _round_begin(r, frame)
        frame["phase"] = "body"
        frame.pop("resume_at", None)
        if node.get("mode") == ir.LOOP_RETRY:
            env = {"vars": {"attempt": frame["iter"]}, "prev": frame.get("last")}
    elif t == ir.T_TRY:
        frame["phase"] = "body"
        for key in ("caught", "pending", "signal"):
            frame.pop(key, None)
    elif t == ir.T_TIMEOUT:
        frame["phase"] = "body"
        if frame.get("deadline") is None:
            # a seat is the timeout's entry: a start input is read now
            # (claunch-jzqu7.2), and an unusable one refuses the move rather
            # than seat a body with a deadline already past
            seconds, bad = _entry_seconds(r, iid, node)
            if bad:
                raise FlowError(f"{shown_label(r.chart, node) or node.id}: {bad}")
            frame["deadline"] = r.now + float(seconds or 0)
    return env


def force_move(target: str, reason: Optional[str] = None, *, by: str = CALLER_USER,
               cwd: Optional[str] = None, scope: Optional[str] = None,
               now: Optional[float] = None) -> Dict[str, Any]:
    """Move the run to ``target`` -- a node its definition marks
    ``force_target: true`` -- as a person's override (docs 2.11).

    The deepest live instance on the root-to-target chain stays; everything
    below it is cancelled (open tasks, delegations, asks, holds), and the
    chain is entered again from there down to the target, each combinator
    seated on the child that leads on (a seq at that index, a cond on that
    branch, a loop in its current iteration, a try in its body). The nodes in
    between run their enter effects; nodes the move skips do not run at all,
    so their ``bind``s and ``do``s are whatever an earlier pass left. A
    target that is live already is entered afresh. ``ir.force_path`` decides
    which chains can be rebuilt; the compiler refuses a mark on one that
    cannot."""
    moved: Dict[str, Any] = {}

    def op(r: Run) -> None:
        _require_progress(r)
        _move_run(r, target, reason, by, moved)

    _mutate(cwd, scope, now, op)
    payload = status(cwd=cwd, scope=scope, now=now, tick=False)
    payload["forced"] = moved
    return payload


def _move_run(r: Run, target: str, reason: Optional[str], by: str, moved: Dict[str, Any],
              granted: Optional[Dict[str, Any]] = None) -> None:
    """The move itself, shared by a person's :func:`force_move` and by the
    approval of the driver's :func:`request_move`. ``granted`` is the request
    this move answers, when it answers one: it rides on the ``forced`` event,
    so the journal says the position was asked for and by whom.

    A pending request that this move does not answer is superseded: the
    person moved the run while the question was open, which answers it."""
    tid = _force_target_id(r.chart, target)
    path, problems = ir.force_path(r.chart, tid)
    if problems:
        raise FlowError(f"cannot move to {target!r}: " + "; ".join(problems))
    cur, k = _move_anchor(r, path)
    left = sorted(rec["node"] for rec in r.inst.values() if rec.get("await"))
    node = r.chart.node(tid)
    pending = pending_move(r.state)
    if granted is None and pending is not None:
        r.emit("move_superseded", request=pending.get("id"), node=pending.get("node"),
               forced_to=tid, by=by)
    r.state.pop(MOVE_REQUEST, None)
    _gate_close(r, target=GATE_MOVE, why=f"the run moved ({by})", by=by)
    r.emit("forced", node=tid, label=node.label or None, by=by, reason=reason or None,
           at=r.inst[cur]["node"], left=left,
           **({"granted": granted.get("id"), "asked_by": granted.get("by")}
              if granted else {}))
    moved.update(node=tid, label=node.label or None, at=r.inst[cur]["node"], left=left)
    _cancel_children(r, cur, "forced")
    env = _seat(r, cur, r.node_of(cur), path[k][1] or {}, reason, by)
    parent = cur
    for j in range(k, len(path) - 1):
        nid, slot = path[j]
        mid = r.chart.node(nid)
        iid = _new_instance(r, mid, parent, (slot or {}).get("role", ""), env)
        err = _apply_effects(r, iid, mid, AT_ENTER)
        if err:
            _complete(r, iid, ir.OUTCOME_FAIL, {"reason": err})
            return
        _queue_triggers(r, iid, mid, AT_ENTER)
        if mid.type == ir.T_SCOPE and not _scope_params(r, iid, mid):
            return
        env = _seat(r, iid, mid, path[j + 1][1] or {}, reason, by)
        parent = iid
    _enter(r, tid, parent, (path[-1][1] or {}).get("role", ""), env)



def _move_anchor(r: Run, path: List[Tuple[str, Optional[Dict[str, Any]]]]) -> Tuple[str, int]:
    """Where a move along ``path`` (``ir.force_path``) lands: the deepest
    live instance on the chain that stays, and the index in ``path`` of the
    first node entered under it. Shared by the move and its preview
    (:func:`move_plan`), so what the approval card shows is what the move
    does."""
    roots = [iid for iid, rec in r.inst.items()
             if rec.get("parent") is None and rec.get("node") == path[0][0]]
    if not roots:
        raise FlowError(f"run {r.state.get('run_id')} has no live root instance to move")
    cur, k = roots[0], 1
    while True:
        kids = [c for c in r.children_of(cur) if r.inst[c]["node"] == path[k][0]]
        if not kids or k == len(path) - 1:
            break
        cur, k = kids[0], k + 1
    return cur, k


def _plan_frame(r: Run, node_id: str, iid: Optional[str] = None) -> Dict[str, Any]:
    node = r.chart.node(node_id)
    out: Dict[str, Any] = {"node": node_id, "label": node.label or None, "type": node.type}
    if node.get("title"):
        out["title"] = node.get("title")
    if iid is not None:
        out["instance"] = iid
        frame = r.inst[iid].get("frame") or {}
        if node.type == ir.T_LOOP and frame.get("iter"):
            out["iter"] = frame["iter"]
    return out


def move_plan(r: Run, target: str) -> Dict[str, Any]:
    """What moving the run to ``target`` would do to its callstack, measured
    the way :func:`_move_run` moves it (claunch-1qsz4): the frames that stay
    (``kept``, root to the anchor), the live frames below the anchor that are
    cancelled (``unwound``; ``rewind`` levels deep), the frames entered from
    the anchor down to the target (``entered``; ``step_in`` levels), the
    callstack paths before and after, and ``relation``:

    - ``reenter``: the target is a live frame now; the move unwinds to it and
      enters it afresh
    - ``branch``: the target is off the current stack under a shared frame
      below the root
    - ``unrelated``: the root is the only frame the target shares with the
      current stack
    - ``step_in``: nothing below the anchor is live; the move only enters

    ``seq`` says where the anchor's sequence goes when the anchor is a seq
    (from its current step to the target's step: ``back``/``forward``/
    ``same``). A plan that cannot be made carries ``problems`` instead."""
    try:
        tid = _force_target_id(r.chart, target)
    except FlowError as e:
        return {"problems": [str(e)]}
    path, problems = ir.force_path(r.chart, tid)
    if problems:
        return {"problems": problems}
    try:
        cur, k = _move_anchor(r, path)
    except FlowError as e:
        return {"problems": [str(e)]}
    kept: List[Dict[str, Any]] = []
    iid: Optional[str] = cur
    while iid is not None:
        kept.insert(0, _plan_frame(r, r.inst[iid]["node"], iid))
        iid = r.inst[iid].get("parent")
    unwound: List[Dict[str, Any]] = []
    leaves: List[List[str]] = []

    def walk(parent: str, depth: int, trail: List[str]) -> None:
        kids = sorted(r.children_of(parent))
        if not kids and parent != cur:
            leaves.append(trail)
        for c in kids:
            unwound.append({**_plan_frame(r, r.inst[c]["node"], c), "depth": depth})
            walk(c, depth + 1, trail + [c])

    walk(cur, 1, [])
    entered = [_plan_frame(r, nid) for nid, _slot in path[k:]]
    # the anchor walk stops above a live target, so it is a cancelled child
    if any(f["node"] == tid and f["depth"] == 1 for f in unwound):
        relation = "reenter"
    elif not unwound:
        relation = "step_in"
    elif len(kept) == 1:
        relation = "unrelated"
    else:
        relation = "branch"
    names = {f["instance"]: f for f in kept + unwound}
    label = lambda f: f.get("label") or f["node"]  # noqa: E731
    before = [[label(f) for f in kept] + [label(names[i]) for i in trail]
              for trail in leaves] or [[label(f) for f in kept]]
    plan: Dict[str, Any] = {
        "target": _plan_frame(r, tid), "relation": relation,
        "anchor": kept[-1], "kept": kept, "unwound": unwound,
        "rewind": max((f["depth"] for f in unwound), default=0),
        "entered": entered, "step_in": len(entered),
        "before": before, "after": [label(f) for f in kept] + [label(f) for f in entered],
    }
    anchor_node = r.node_of(cur)
    slot = path[k][1] or {}
    if anchor_node.type == ir.T_SEQ and "idx" in slot:
        steps = list(anchor_node.get("children") or [])
        now_idx = (r.inst[cur].get("frame") or {}).get("idx")
        to_idx = int(slot["idx"])
        seq: Dict[str, Any] = {"steps": len(steps), "to": to_idx,
                               "to_label": label(_plan_frame(r, steps[to_idx]))}
        if isinstance(now_idx, int) and 0 <= now_idx < len(steps):
            seq.update(at=now_idx, at_label=label(_plan_frame(r, steps[now_idx])),
                       direction=("back" if to_idx < now_idx else
                                  "forward" if to_idx > now_idx else "same"))
        plan["seq"] = seq
    return plan


def move_plan_line(plan: Dict[str, Any]) -> str:
    """:func:`move_plan` in one line, for a surface that has one line (the
    terminal strip's answer): the relation, the levels unwound and entered,
    and the frame the move lands under."""
    if not plan or plan.get("problems"):
        return "callstack effect unknown"
    name = lambda f: (f or {}).get("label") or (f or {}).get("node") or "?"  # noqa: E731
    anchor, target = name(plan.get("anchor")), name(plan.get("target"))
    head = {
        "reenter": f"re-enters live {target!r}",
        "branch": f"off the callstack under {anchor!r}",
        "unrelated": f"unrelated to the callstack: shares only the root {anchor!r}",
        "step_in": f"steps in under {anchor!r}",
    }.get(str(plan.get("relation")), f"moves to {target!r}")
    return f"{head}; rewind {plan.get('rewind', 0)}, step in {plan.get('step_in', 0)}"


def step_out(instance: str, outcome: str = ir.OUTCOME_OK, value: Any = None,
             reason: Optional[str] = None, *, by: str = CALLER_USER,
             expected_run: Optional[str] = None,
             cwd: Optional[str] = None, scope: Optional[str] = None,
             now: Optional[float] = None) -> Dict[str, Any]:
    """Release one live container and return to its parent, as a user override.

    Unlike force_move (re-entry), this cancels the remaining subtree and
    delivers a result to the caller. Existing data and external effects stay.
    An exact instance id prevents a stale page from releasing a later visit.
    """
    def op(r: Run) -> None:
        _require_progress(r)
        if by != CALLER_USER:
            raise FlowError("step out is a user operation")
        if expected_run is not None and r.state.get("run_id") != expected_run:
            raise FlowError("run changed; refresh the callstack")
        inst = r.inst.get(instance)
        if inst is None:
            raise FlowError(f"no live frame {instance!r}; refresh the callstack")
        node = r.node_of(instance)
        if inst.get("parent") is None or node.type in (ir.T_TASK, ir.T_WAIT, ir.T_CONTROL):
            raise FlowError("step out requires a non-root container frame")
        result = fill_optional(returns_of(node), outcome, value)
        errors = validate_result(returns_of(node), outcome, result,
                                 qtypes=(r.chart.meta or {}).get("question_types") or {},
                                 params=r.env(instance).get("params"))
        if errors:
            raise FlowError("step out refused: " + "; ".join(errors))
        pending = pending_move(r.state)
        if pending:
            r.emit("move_superseded", request=pending.get("id"), node=pending.get("node"),
                   stepped_out=instance, by=by)
        r.state.pop(MOVE_REQUEST, None)
        r.emit("stepped_out", instance=instance, node=node.id, parent=inst["parent"],
               outcome=outcome, value=result, reason=reason or None, by=by)
        inst["await"] = None
        _release_holds(r, instance)
        _cancel_children(r, instance, "step_out")
        # A selected try still runs its finally body, just as a return does.
        if node.type == ir.T_TRY and inst["frame"].get("phase") != "finally":
            _try_finally(r, instance, outcome, result)
        else:
            _complete(r, instance, outcome, result)

    _mutate(cwd, scope, now, op)
    return status(cwd=cwd, scope=scope, now=now, tick=False)


def pending_move(state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The driver's unanswered move request on this run, if any."""
    req = state.get(MOVE_REQUEST)
    if isinstance(req, dict) and not req.get("decision"):
        return req
    return None


# ---------------------------------------------------------------------------
# replacing a live run's definition (claunch-f1og0)
#
# A run's chart was fixed at start: editing the definition changed nothing
# until the next round (``_next_round_chart``). That is wrong for the changes
# an operator needs to land mid-run -- a new permission gate, a new step, a
# changed capability set -- which cannot wait for a round boundary that may be
# hours away.
#
# The replacement keeps the live callstack. Matching is by node id plus the
# parent chain plus the node type (the user's choice on claunch-f1og0): a task
# node's id is its author name in ``nodes:`` (frontend._compile_task), so
# editing a prompt, adding a gate or adding a step leaves it alone, while
# renaming a task changes it -- and a rename is refused rather than guessed at.

#: State key recording the last applied replacement: the definition the run
#: now runs, so a second check does not offer the same update twice.
DEFINITION_UPDATE = "definition_update"


def chart_digest(chart: ir.Chart) -> str:
    """Content digest of a chart, for "did the definition actually change?".

    Two provenance fields are dropped first, because they move without the
    definition changing and would otherwise report a change on every check:

    - ``source`` is the file the chart was compiled from. The daemon pins the
      package layer to ``<daemon dir>/cflow2-package/<name>.yaml`` and records
      that path at start, while a reload by name resolves through the layers
      to the live package directory -- different strings, same definition.
    - ``src`` on every node is ``<basename>:<line>``, so any line inserted
      anywhere in the file moves it.

    What is left is what a person means by "the definition changed": the node
    tree, its types, prompts, gates, capabilities and data.

    A key in :data:`COMPILER_DEFAULT_KEYS` is dropped when its value is unset
    (``None``, ``False``, ``[]``, ``{}``), and only at the position the
    compiler writes it (:func:`_drop_compiler_defaults`). A compiler that
    learns a new key writes it with its default into every chart it compiles;
    a snapshot written before that key existed lacks it, and compared raw,
    every live run read as changed after each such compiler change
    (claunch-l2jh0.5). Any other entry counts as written, an unset one too: a
    ``default: false`` added to an input or a param, a ``lit: false`` in a
    call's ``with``, a data map's ``lock: false`` are definition changes.
    """
    import hashlib

    data = chart.to_dict()
    data.pop("source", None)
    nodes = data.get("nodes")
    if isinstance(nodes, dict):
        for node in nodes.values():
            if isinstance(node, dict):
                node.pop("src", None)
    _drop_compiler_defaults(data)
    text = json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


#: The keys a compiler wrote with their default into every chart after the
#: snapshots of then-live runs were taken, by the position they sit at
#: (claunch-l2jh0.5). Measured by compiling each live run's definition, from
#: the package tree of its start time, with the current compiler and listing
#: every entry absent from the snapshot whose value is unset. A key added to
#: the compiler later with a default joins the list at its position.
COMPILER_DEFAULT_KEYS: Dict[str, Tuple[str, ...]] = {
    # ``nodes.<id>``: loop hold_key/limit_hold/rounds/self_answer/visit_hold,
    # a task's criteria, a group's allow
    "node": ("allow", "criteria", "hold_key", "limit_hold", "rounds", "self_answer",
             "visit_hold"),
    # ``nodes.<id>.ask``
    "ask": ("criteria", "criteria_param", "delegate", "delegate_param", "on_unroutable",
            "timeout_param", "urgent"),
    # each entry of ``nodes.<id>.ask.from``
    "ask_from": ("owner",),
    # ``meta.inputs.<name>`` (the declaration, not its value)
    "input": ("group", "lock", "options", "round_reset", "wide"),
}


def _unset(value: Any) -> bool:
    return value is None or value is False or value == [] or value == {}


def _drop_unset(mapping: Any, keys: Tuple[str, ...]) -> None:
    if isinstance(mapping, dict):
        for key in keys:
            if key in mapping and _unset(mapping[key]):
                del mapping[key]


def _drop_compiler_defaults(data: Dict[str, Any]) -> None:
    """Drop, in place, the :data:`COMPILER_DEFAULT_KEYS` whose value is unset
    from a chart dict -- at their own positions only, never inside a
    definition's data, params, input values, ``default``, ``with`` or ``lit``."""
    nodes = data.get("nodes")
    for node in (nodes.values() if isinstance(nodes, dict) else ()):
        if not isinstance(node, dict):
            continue
        _drop_unset(node, COMPILER_DEFAULT_KEYS["node"])
        ask = node.get("ask")
        if isinstance(ask, dict):
            _drop_unset(ask, COMPILER_DEFAULT_KEYS["ask"])
            for entry in ask.get("from") or ():
                _drop_unset(entry, COMPILER_DEFAULT_KEYS["ask_from"])
    meta = data.get("meta")
    inputs = meta.get("inputs") if isinstance(meta, dict) else None
    for decl in (inputs.values() if isinstance(inputs, dict) else ()):
        _drop_unset(decl, COMPILER_DEFAULT_KEYS["input"])


def _chart_parent(chart: ir.Chart, node_id: str) -> Optional[str]:
    node = chart.nodes.get(node_id)
    return node.parent if node is not None else None


def match_instances(r: Run, chart: ir.Chart) -> List[Dict[str, Any]]:
    """The live instances ``chart`` cannot carry, each with the axis that failed.

    Three axes, all required (claunch-f1og0): the instance's node id exists in
    the new chart; its node type is the same; and its parent chain is the same
    sequence of node ids. An empty list means every live frame has a seat, so
    the run's callstack survives the replacement.
    """
    problems: List[Dict[str, Any]] = []
    for iid in sorted(r.inst):
        inst = r.inst[iid]
        node_id = str(inst.get("node") or "")
        old = r.chart.nodes.get(node_id)
        new = chart.nodes.get(node_id)
        if new is None:
            problems.append({"instance": iid, "node": node_id, "label": (old.label if old else None),
                             "why": "no node with this id in the new definition"})
            continue
        if old is not None and old.type != new.type:
            problems.append({"instance": iid, "node": node_id, "label": new.label or None,
                             "why": f"node type changed: {old.type} -> {new.type}"})
            continue
        parent = inst.get("parent")
        if parent is None:
            if new.parent is not None:
                problems.append({"instance": iid, "node": node_id, "label": new.label or None,
                                 "why": "was the root frame; the new definition nests it under "
                                        f"{new.parent!r}"})
            continue
        up = r.inst.get(parent)
        if up is None:
            problems.append({"instance": iid, "node": node_id, "label": new.label or None,
                             "why": f"parent instance {parent!r} is not live"})
            continue
        want = str(up.get("node") or "")
        if new.parent != want:
            problems.append({"instance": iid, "node": node_id, "label": new.label or None,
                             "why": f"parent chain changed: was under {want!r}, "
                                    f"now under {new.parent!r}"})
    return problems


def _reseat_frames(r: Run, chart: ir.Chart) -> int:
    """Point positional frames at the same child node in the new chart.

    A ``seq`` keeps its place as an index into ``children`` and a ``cond`` as an
    index into ``branches``. Matching by node id does not protect those two
    indices: inserting a step *before* the live one shifts every later index,
    and the run would then advance into the wrong sibling. This re-derives each
    index from the live child's node id, so the callstack keeps its seat as
    well as its identity. Returns how many frames were re-seated.
    """
    moved = 0
    for iid, inst in r.inst.items():
        node = chart.nodes.get(str(inst.get("node") or ""))
        if node is None:
            continue
        kids = [c for c in r.children_of(iid) if r.inst[c].get("node")]
        if not kids:
            continue
        child = str(r.inst[kids[0]]["node"])
        frame = inst.setdefault("frame", {})
        if node.type == ir.T_SEQ:
            children = node.get("children") or []
            if child in children and frame.get("idx") != children.index(child):
                frame["idx"] = children.index(child)
                moved += 1
        elif node.type == ir.T_COND:
            for i, br in enumerate(node.get("branches") or []):
                if br.get("child") == child and frame.get("branch") != i:
                    frame["branch"] = i
                    moved += 1
                    break
    return moved


def _definition_refs(state: Dict[str, Any]) -> List[str]:
    refs = [str(state.get("workflow") or "")]
    source = str(state.get("source") or "")
    if source and source not in refs:
        refs.append(source)
    return [ref for ref in refs if ref]


def current_chart(state: Dict[str, Any], cwd: Optional[str] = None) -> Tuple[Optional[ir.Chart], str]:
    """The definition as the layers resolve it now, or ``(None, why)``."""
    problems: List[str] = []
    for ref in _definition_refs(state):
        try:
            return load_definition(ref, cwd), ""
        except Exception as exc:  # noqa: BLE001 - the reason is reported, not raised
            problems.append(f"{ref}: {exc}")
    return None, "; ".join(problems) or "the run records no definition to reload"


def _fold_inputs(chart: ir.Chart, values: Optional[Dict[str, Any]]) -> ir.Chart:
    """``chart`` (as :func:`load_definition` returns it) with ``values``
    folded in the way :func:`start` folds them -- invariant rules, their
    monitors, acceptance checks, ``data.inputs`` (claunch-31aee.1).

    A run's snapshot is the folded chart, so a reloaded definition is folded
    the same way before it is compared with the snapshot or put in its place:
    compared raw, every run with inputs reads as changed, and put in raw, the
    tasks entered after the update lose the user's invariants and acceptance
    checks. A chart that declares no inputs and gets no values is returned
    as is, as :func:`_apply_inputs` does at start."""
    if (chart.meta or {}).get("inputs_applied"):
        return chart
    if not ((chart.meta or {}).get("inputs") or {}) and not values:
        return chart
    from . import inputs as inputs_mod
    try:
        return inputs_mod.apply(chart, dict(values or {}))
    except ValueError as exc:
        raise FlowError(str(exc))


def _snapshot_inputs(chart: ir.Chart) -> Optional[Dict[str, Any]]:
    """The input values folded into a run's snapshot, ``None`` if none were."""
    if not (chart.meta or {}).get("inputs_applied"):
        return None
    return (chart.data or {}).get("inputs") or {}


def definition_check(*, cwd: Optional[str] = None, scope: Optional[str] = None,
                     now: Optional[float] = None, chart: Optional[ir.Chart] = None) -> Dict[str, Any]:
    """Whether this run's definition moved on, and whether it can be applied.

    ``state`` is one of:

    - ``none``: no run in the slot.
    - ``unreadable``: the definition could not be reloaded (``reason`` says why).
    - ``same``: the run already runs the definition the layers resolve now.
    - ``differs``: the definition changed and every live frame has a seat
      (``problems`` is empty) -- the update can be applied.
    - ``mismatch``: the definition changed but at least one live frame has no
      seat; ``problems`` names each one.
    """
    st = RunStore(cwd, scope)
    if not st.exists():
        return {"state": "none", "scope": st.scope, "cwd": str(st.cwd)}
    r = Run.load(st, now)
    snapshot = r.chart
    fresh = chart
    if fresh is None:
        fresh, why = current_chart(r.state, str(st.cwd))
        if fresh is None:
            return {"state": "unreadable", "reason": why, "workflow": r.state.get("workflow"),
                    "scope": r.state.get("scope"), "snapshot": chart_digest(snapshot),
                    "status": r.status, "run": r.state.get("run_id")}
    fresh = _fold_inputs(fresh, _snapshot_inputs(snapshot))
    if chart_digest(fresh) == chart_digest(snapshot):
        return {"state": "same", "workflow": r.state.get("workflow"),
                "scope": r.state.get("scope"), "snapshot": chart_digest(snapshot),
                "status": r.status, "run": r.state.get("run_id")}
    problems = match_instances(r, fresh)
    return {
        "state": "mismatch" if problems else "differs",
        "workflow": r.state.get("workflow"), "scope": r.state.get("scope"),
        "run": r.state.get("run_id"), "status": r.status,
        "snapshot": chart_digest(snapshot), "current": chart_digest(fresh),
        "source": fresh.source or None, "problems": problems,
        "instances": len(r.inst),
    }


def update_definition(*, cwd: Optional[str] = None, scope: Optional[str] = None,
                      now: Optional[float] = None, by: str = CALLER_USER,
                      expected_run: Optional[str] = None) -> Dict[str, Any]:
    """Replace a live run's definition with the one the layers resolve now.

    Refused unless every live frame matches the new chart (see
    :func:`match_instances`): a run that cannot keep its callstack keeps its
    old definition and is told which frame blocked it. Prompt text changes do
    not reach a task that is already running -- only the structure the run has
    not entered yet, its gates and its capabilities change under it.
    """
    out: Dict[str, Any] = {}

    def op(r: Run) -> None:
        _require_progress(r)
        if expected_run is not None and r.state.get("run_id") != expected_run:
            raise FlowError("run changed; refresh the page")
        fresh, why = current_chart(r.state, str(r.store.cwd))
        if fresh is None:
            raise FlowError(f"cannot reload the definition: {why}")
        before = chart_digest(r.chart)
        # compared folded with the snapshot's own values: a person's input
        # write since start is not a definition change
        if chart_digest(_fold_inputs(fresh, _snapshot_inputs(r.chart))) == before:
            out.update(applied=False, reason="the run already runs this definition",
                       before=before, after=before)
            return
        problems = match_instances(r, fresh)
        if problems:
            raise FlowError(
                "definition update refused: the live callstack has no seat in the new "
                "definition -- " + "; ".join(
                    f"{p['instance']} ({p['node']}): {p['why']}" for p in problems))
        reseated = _reseat_frames(r, fresh)
        filled = _fill_new_inputs(r, fresh)
        # the run's values with the keys just filled; the check types take
        # no ``set_by``, so their values here are still the start values
        fresh = _fold_inputs(fresh, (r.state.get("data") or {}).get("inputs"))
        after = chart_digest(fresh)
        r.chart = fresh
        r.new_chart = fresh
        r.state[DEFINITION_UPDATE] = {
            "at": store_mod.utcnow(), "by": by, "before": before, "after": after,
            "source": fresh.source or None, "instances": len(r.inst),
            "reseated": reseated, "inputs_added": sorted(filled),
        }
        r.emit("definition_updated", before=before, after=after,
               source=fresh.source or None, instances=len(r.inst), reseated=reseated, by=by,
               inputs_added=sorted(filled))
        out.update(applied=True, before=before, after=after, instances=len(r.inst),
                   reseated=reseated, source=fresh.source or None,
                   inputs_added=sorted(filled))

    _mutate(cwd, scope, now, op)
    out.update(scope=scope or None, cwd=None)
    return out


#: ``by`` of the ``input_set`` a definition update writes for an input the
#: new definition declares and the live run did not hold (claunch-31aee).
BY_DEFINITION_UPDATE = "definition-update"


def _fill_new_inputs(r: Run, chart: ir.Chart) -> Dict[str, Any]:
    """Give the live run a value for every input ``chart`` declares that its
    ``data.inputs`` does not hold yet: the declared default, else the type's
    empty value (:func:`.inputs.initial`), then a lock that holds for the
    result. Returns name -> value written.

    A run's ``data.inputs`` is filled at start from the definition it started
    with, so an input a later definition adds has no key there and every
    ``${data.inputs.<name>}`` in a prompt renders unresolved (claunch-31aee).
    Only absent keys are written: an input the run already holds -- a start
    value, a person's write -- keeps it, and a default changed by the new
    definition does not reach back into a running run. An input the new
    definition no longer declares is left where it is."""
    from . import inputs as inputs_mod

    decls = (chart.meta or {}).get("inputs") or {}
    data = r.state.setdefault("data", {})
    current = dict(data.get("inputs") or {})
    added = {name: inputs_mod.initial(decl) for name, decl in decls.items()
             if name not in current}
    if not added:
        return {}
    merged = {**current, **added}
    # a lock on a new input holds it at its value; held-over inputs are not
    # re-locked here -- that is a write of their ``by`` input's business
    for name, value in inputs_mod.forced(decls, merged).items():
        if name in added:
            merged[name] = added[name] = value
    data["inputs"] = merged
    for name, value in added.items():
        r.emit("input_set", name=name, value=value, by=BY_DEFINITION_UPDATE)
        r.events[-1]["was"] = None
    return added



def _opened_at(r: Run, iid: str, kind: str) -> Dict[str, Any]:
    """``{"opened_at": <epoch>}`` for the hold ``kind`` on instance ``iid``,
    or ``{}`` when the run carries no such hold.

    A gate's notification says how long the request has waited
    (claunch-l9znm.1), and that is the run's own stamp for the moment it
    started waiting on a person -- not when a dashboard first saw the card.
    Each hold kind is stamped where it is created (``_loop_limit``,
    ``_visit_limit``); a state written by an older run has no stamp, and the
    caller then leaves the field out rather than inventing one."""
    for a in r.state.get("approvals") or []:
        if a.get("kind") == kind and a.get("instance") == iid:
            at = a.get("opened_at")
            if isinstance(at, (int, float)) and not isinstance(at, bool):
                return {"opened_at": float(at)}
            return {}
    return {}


def _require_no_move_request(r: Run) -> None:
    """A pending move request holds the driver: the run does not advance by
    the driver's hand until a person answers it (v1's ``waiting_goto``)."""
    pending = pending_move(r.state)
    if pending is not None and pending.get("filed_by") == FILED_BY_PARENT:
        raise FlowError(
            f"your parent session {pending.get('by')} asked a person to move this run to "
            f"{pending.get('node')!r} ({pending.get('id')}): {pending.get('reason')}. The run "
            f"does not advance by your hand until a person answers. Stop your turn. The "
            f"request is your parent's: you cannot withdraw it -- if it is wrong, say so to "
            f"{pending.get('by')} in your parent-child thread")
    if pending is not None:
        what = (f"a person to report {pending.get('label') or pending.get('node')!r} as "
                f"{pending.get('outcome')!r}" if pending.get("kind") == MOVE_KIND_REPORT
                else f"this run to be moved to {pending.get('node')!r}")
        raise FlowError(
            f"you asked for {what} "
            f"({pending.get('id')}) and nobody has answered yet; the run does not advance "
            f"by your hand until a person does. Stop your turn. If the reason stopped being "
            f"true, withdraw it with flow_request_move(cancel=true)")


def request_move(target: str, reason: str, *, by: str, cwd: Optional[str] = None,
                 scope: Optional[str] = None, now: Optional[float] = None,
                 outcome: Optional[str] = None, value: Any = None) -> Dict[str, Any]:
    """The driver's side of an off-route move: ask a person to move the run
    to ``target`` -- a node the definition marks ``force_target`` -- and hold
    until they answer (docs 2.11). Moves nothing.

    Why a request and not a move: the definition is the run's account of
    what may happen, and a driver that could re-position its own run could
    walk out of any ask or choice put in front of it. But the work does
    out-run the definition -- a new instruction arrives while the run waits
    for its end decision -- and without this door the driver's only way
    forward was to do the work outside the run (claunch-kgfr5). A person
    answers with :func:`resolve_move` (the run page, ``claunch cflow2 move
    --approve|--deny``, or -- when the driver has a parent session -- that
    parent with ``flow_move``, claunch-vjp4y), or moves the run elsewhere with
    :func:`force_move`, which supersedes the request.

    With ``outcome`` the request is of the other kind (claunch-vwmoj): a
    person reports the active task ``target`` with ``outcome``/``value`` --
    the forced report of 2.11, asked for instead of typed out as a CLI line
    for the user to run. The result is checked against the task's
    ``returns`` now, so nobody is asked to grant a report the engine would
    refuse. The task's ``verify`` runs on the grant as it would on any
    report -- a person's grant does not exempt the result from it."""
    if outcome is not None:
        return _request_report(target, reason, outcome, value, by=by, cwd=cwd,
                               scope=scope, now=now)
    if value is not None:
        raise FlowError("'value' belongs to a report request: give 'outcome' too (and "
                        "name the active task in 'node')")
    note = (reason or "").strip()
    if not note:
        raise FlowError("'reason' is required: the person answering has not watched you "
                        "work, and a node name on its own is not something anyone can "
                        "approve or refuse")
    filed: Dict[str, Any] = {}

    def op(r: Run) -> None:
        _require_progress(r)
        tid = _force_target_id(r.chart, target)
        _path, problems = ir.force_path(r.chart, tid)
        if problems:
            raise FlowError(f"cannot move to {target!r}: " + "; ".join(problems))
        node = r.chart.node(tid)
        previous = pending_move(r.state)
        _refuse_over_parent_request(previous)
        request = {
            "id": f"mr-{secrets.token_hex(3)}", "kind": MOVE_KIND_MOVE,
            "node": tid, "label": node.label or None,
            "title": node.get("title") or None, "reason": note, "by": by,
            "from": sorted(rec["node"] for rec in r.inst.values() if rec.get("await")),
            "at": _iso(r.now),
        }
        r.state[MOVE_REQUEST] = request
        r.emit("move_requested", request=request["id"], node=tid, label=node.label or None,
               by=by, reason=note, left=request["from"],
               **({"replaces": previous.get("id")} if previous else {}))
        # the request is a person's gate: the run's ``gates.move`` may route it
        # to the parent too, with the verdicts it allows (claunch-vjp4y.2.1)
        _gate_open_move(r, request)
        filed.update(request)

    _mutate(cwd, scope, now, op)
    payload = status(cwd=cwd, scope=scope, now=now, tick=False)
    payload["move_request"] = filed
    payload["note"] = (
        "recorded; the run does not advance by your hand until a person answers. Stop "
        "your turn and write them the decision brief -- where the run has to go, what "
        "you found that the definition declares no route for, what redoing from there "
        "costs, and what staying costs. They answer from the run page (Move / Refuse) or "
        "with 'claunch cflow2 move --approve' / '--deny'; they may also move the run "
        "somewhere else with 'claunch cflow2 move <node>'")
    return payload


def _request_report(target: str, reason: str, outcome: str, value: Any, *, by: str, cwd: Optional[str], scope: Optional[str],
                    now: Optional[float]) -> Dict[str, Any]:
    """The report kind of :func:`request_move`: file a request that a person
    report the active task ``target``. Moves nothing and holds the driver
    like a move request does."""
    note = (reason or "").strip()
    if not note:
        raise FlowError("'reason' is required: the person answering has not watched you "
                        "work -- say why the task cannot be reported the normal way, with "
                        "the evidence (the verify output, the command you ran instead)")
    outcome = str(outcome or "").strip()
    if not outcome:
        raise FlowError("'outcome' must name one of the task's declared outcomes")
    filed: Dict[str, Any] = {}

    def op(r: Run) -> None:
        _require_progress(r)
        iid = _task_for_report(r, target)
        n, recorded = _check_report(r, iid, outcome, value)
        previous = pending_move(r.state)
        _refuse_over_parent_request(previous)
        last = r.inst[iid]["frame"].get("last_verify") or None
        request = {
            "id": f"mr-{secrets.token_hex(3)}", "kind": MOVE_KIND_REPORT,
            "node": n.id, "instance": iid, "label": n.label or None,
            "title": n.get("title") or None, "outcome": outcome, "value": recorded,
            "reason": note, "by": by,
            "from": [iid], "at": _iso(r.now),
            **({"last_verify": last} if last else {}),
        }
        r.state[MOVE_REQUEST] = request
        r.emit("move_requested", request=request["id"], kind=MOVE_KIND_REPORT, node=n.id,
               instance=iid, label=n.label or None, by=by, reason=note, outcome=outcome,
               **({"replaces": previous.get("id")} if previous else {}))
        _gate_open_move(r, request)
        filed.update(request)

    _mutate(cwd, scope, now, op)
    payload = status(cwd=cwd, scope=scope, now=now, tick=False)
    payload["move_request"] = filed
    payload["note"] = (
        "recorded; the run does not advance by your hand until a person answers. Stop your "
        "turn and write them the decision brief -- which task, the result you ask them to "
        "report, why the normal report cannot carry it (the evidence), and that its verify "
        "still runs on the grant. They answer from the run page (Report / Refuse) or with 'claunch cflow2 move "
        "--approve' / '--deny'")
    return payload


def _refuse_over_parent_request(previous: Optional[Dict[str, Any]]) -> None:
    """A driver's request does not replace one its parent filed."""
    if previous is not None and previous.get("filed_by") == FILED_BY_PARENT:
        raise FlowError(
            f"your parent session {previous.get('by')} has a move request waiting on this run "
            f"({previous.get('id')}); yours cannot replace it. Wait for a person's answer, or "
            f"ask {previous.get('by')} to withdraw it")


def request_child_move(target: str, reason: str, *, parent: str, cwd: Optional[str] = None,
                       scope: Optional[str] = None,
                       now: Optional[float] = None) -> Dict[str, Any]:
    """The parent's side of an off-route move on its child's run
    (claunch-pubfq): the parent's plan changed and the child's plan has to be
    redone, so the parent asks a person to move the child's run to
    ``target`` (a ``force_target`` node, typically ``item`` -- plan again).

    It is a request like the driver's (:func:`request_move`) and moves
    nothing. Three things differ, all because the asker is the one session
    that may otherwise answer move requests: the request is marked
    ``filed_by: parent`` and no gate ask routes it back to that parent; only
    a person answers it (:func:`resolve_move` refuses the parent's hand); and
    only the parent withdraws it (:func:`cancel_child_move`). A request the
    driver filed already is not replaced -- the parent is told to wait. No
    deadline approves it: it waits for a person's answer."""
    parent = str(parent or "").strip()
    note = (reason or "").strip()
    if not parent:
        raise FlowError("the requesting parent session is required")
    if not note:
        raise FlowError("'reason' is required: what changed in your plan and why the child's "
                        "plan has to be redone -- the person answering has not watched either")
    filed: Dict[str, Any] = {}

    def op(r: Run) -> None:
        if driver_parent_of(r.state) != parent or parent == driver_of(r.state):
            raise FlowError(
                f"{parent} is not the parent of this run's driver "
                f"({driver_of(r.state) or 'none'}; its parent is "
                f"{driver_parent_of(r.state) or 'none'}): only the parent asks to move a "
                f"child's run")
        _require_progress(r)
        previous = pending_move(r.state)
        if previous is not None and previous.get("filed_by") != FILED_BY_PARENT:
            raise FlowError(
                f"the child already has its own move request waiting ({previous.get('id')}, "
                f"to {previous.get('node')!r}: {previous.get('reason')}); yours would replace "
                f"it. Wait until a person answers it, or answer it yourself with flow_move")
        tid = _force_target_id(r.chart, target)
        _path, problems = ir.force_path(r.chart, tid)
        if problems:
            raise FlowError(f"cannot move to {target!r}: " + "; ".join(problems))
        node = r.chart.node(tid)
        request = {
            "id": f"mr-{secrets.token_hex(3)}", "kind": MOVE_KIND_MOVE,
            "node": tid, "label": node.label or None,
            "title": node.get("title") or None, "reason": note, "by": parent,
            "filed_by": FILED_BY_PARENT,
            "from": sorted(rec["node"] for rec in r.inst.values() if rec.get("await")),
            "at": _iso(r.now),
        }
        r.state[MOVE_REQUEST] = request
        r.emit("move_requested", request=request["id"], node=tid, label=node.label or None,
               by=parent, filed_by=FILED_BY_PARENT, reason=note, left=request["from"],
               **({"replaces": previous.get("id")} if previous else {}))
        filed.update(request)

    _mutate(cwd, scope, now, op)
    payload = status(cwd=cwd, scope=scope, now=now, tick=False)
    payload["move_request"] = filed
    payload["note"] = (
        "recorded on the child's run; a person answers it (the child's run page Move / "
        "Refuse, or 'claunch cflow2 move --approve|--deny' in the child's directory). You "
        "cannot grant it yourself, and nothing approves it on a deadline. The child's run "
        "does not advance by its hand until then. Tell the person why (a thread, or "
        "flow_nudge on your own run is not this); withdraw it with "
        "flow_request_child_move(cancel=true) if the reason stops being true")
    return payload


def cancel_child_move(*, parent: str, cwd: Optional[str] = None, scope: Optional[str] = None,
                      now: Optional[float] = None) -> Dict[str, Any]:
    """Withdraw the move request ``parent`` filed on its child's run."""
    parent = str(parent or "").strip()

    def op(r: Run) -> None:
        pending = pending_move(r.state)
        if pending is None or pending.get("filed_by") != FILED_BY_PARENT:
            raise FlowError("no move request of yours is pending on this run")
        if pending.get("by") != parent or driver_parent_of(r.state) != parent:
            raise FlowError(f"the pending request was filed by {pending.get('by')}; only it "
                            f"withdraws it")
        r.state.pop(MOVE_REQUEST, None)
        r.emit("move_withdrawn", request=pending.get("id"), node=pending.get("node"), by=parent,
               filed_by=FILED_BY_PARENT)

    _mutate(cwd, scope, now, op)
    payload = status(cwd=cwd, scope=scope, now=now, tick=False)
    payload["note"] = "your request is withdrawn; the child's run continues from where it stands"
    return payload


def cancel_move_request(*, by: str, cwd: Optional[str] = None, scope: Optional[str] = None,
                        now: Optional[float] = None) -> Dict[str, Any]:
    """Withdraw the driver's pending move request (the reason stopped being
    true), so nobody is left holding a question no answer helps."""
    def op(r: Run) -> None:
        pending = pending_move(r.state)
        if pending is None:
            raise FlowError("no pending move request on this run")
        if pending.get("filed_by") == FILED_BY_PARENT:
            raise FlowError(
                f"the pending request ({pending.get('id')}) is your parent session "
                f"{pending.get('by')}'s, not yours: you cannot withdraw it. A person answers "
                f"it; if it is wrong, tell {pending.get('by')} in your parent-child thread")
        r.state.pop(MOVE_REQUEST, None)
        r.emit("move_withdrawn", request=pending.get("id"), node=pending.get("node"), by=by)
        _gate_close(r, target=GATE_MOVE, instance=str(pending.get("id")),
                    why="the driver withdrew the request", by=by)

    _mutate(cwd, scope, now, op)
    payload = status(cwd=cwd, scope=scope, now=now, tick=False)
    payload["note"] = "request withdrawn; the run continues from where it stands"
    return payload


def resolve_move(decision: str, *, by: str = CALLER_USER, reason: Optional[str] = None,
                 cwd: Optional[str] = None, scope: Optional[str] = None,
                 now: Optional[float] = None,
                 verify_runner: Optional[VerifyRunner] = None,
                 caller: str = CALLER_USER) -> Dict[str, Any]:
    """Answer the driver's pending move request.

    ``caller`` is the authority the answer stands on. ``CALLER_USER`` is a
    person -- the CLI outside the driving session and the dashboard -- and
    needs no check. ``CALLER_PARENT`` is the driver's parent session
    (claunch-vjp4y); it is the one agent-side grade of grant, and it is
    checked here rather than by its caller: the grant is the thing a bad
    caller would most want to fake. The driver itself never qualifies -- a
    grant the asker can give itself is not a grant -- and neither does any
    session that is not the parent recorded on the run.

    ``approve`` performs the move asked for (:func:`_move_run`, journaled
    ``move_approved`` then ``forced`` with ``granted``); ``deny`` leaves the
    run where it is and keeps the refusal on the run for its driver to read
    on its next ``flow_status``, until it files another request or the run
    moves."""
    verdict = (decision or "").strip().lower()
    if verdict not in ("approve", "deny"):
        raise FlowError(f"decision must be 'approve' or 'deny', not {decision!r}")
    note = (reason or "").strip()
    out: Dict[str, Any] = {}
    job: Dict[str, Any] = {}

    def op(r: Run) -> None:
        if caller != CALLER_USER and gate_authority(r.state, by) != CALLER_PARENT:
            raise FlowError(
                f"{by or 'this caller'} may not answer this run's move request: it is the "
                f"user's, and only the driving session's parent "
                f"({driver_parent_of(r.state) or 'none'}) answers it in the hierarchy")
        pending = pending_move(r.state)
        if pending is None:
            raise FlowError("no pending move request on this run")
        if caller != CALLER_USER and pending.get("filed_by") == FILED_BY_PARENT:
            raise FlowError(
                f"this move request ({pending.get('id')}) was filed by the parent session "
                f"{pending.get('by')}; only a person answers it -- a grant its asker gives "
                f"itself is not a grant")
        out.update(_apply_move_verdict(r, pending, verdict, by=by, note=note,
                                       verify_runner=verify_runner, now=now, job=job))
        # a person's or the parent's own answer closes the gate ask that
        # asked the parent too (claunch-vjp4y.2.1); it is one record per
        # request, so no ``skip`` is needed here
        _gate_close(r, target=GATE_MOVE, instance=str(pending.get("id")),
                    why=f"answered by {by}: {verdict}", by=by)

    _mutate(cwd, scope, now, op)
    payload = _with_verify_note(status(cwd=cwd, scope=scope, now=now, tick=False), job)
    payload.update(out)
    return payload


def _apply_move_verdict(r: Run, pending: Dict[str, Any], verdict: str, *, by: str,
                        note: str, verify_runner: Optional[VerifyRunner],
                        now: Optional[float], job: Dict[str, Any]) -> Dict[str, Any]:
    """Apply an ``approve``/``deny`` verdict to the pending request.

    Shared by :func:`resolve_move` (a person, or the parent typing the
    answer) and by a gate ask's answer (:func:`_gate_apply`), so the two
    doors do the same thing and journal it the same way."""
    out: Dict[str, Any] = {}
    if verdict == "approve":
        _require_progress(r)
        if pending.get("kind") == MOVE_KIND_REPORT:
            iid = str(pending.get("instance") or "")
            if (r.inst.get(iid) or {}).get("await") != AW_TASK:
                raise FlowError(f"task {pending.get('label') or pending.get('node')} "
                                f"({iid}) is no longer waiting for a report; refuse the "
                                f"request (--deny) and let the driver ask again")
            r.emit("move_approved", request=pending.get("id"), node=pending.get("node"),
                   by=by, reason=note or None)
            r.state.pop(MOVE_REQUEST, None)
            text = (f"reported by a person on {pending.get('by') or 'the driver'}'s "
                    f"request ({pending.get('id')}): {pending.get('reason')}"
                    + (f" -- {note}" if note else ""))
            _report_task(r, iid, pending["outcome"], pending.get("value"), text, by,
                         verify_runner, now, job)
            out.update(move_request={**pending, "decision": "approved"})
            return out
        r.emit("move_approved", request=pending.get("id"), node=pending.get("node"),
               by=by, reason=note or None)
        moved: Dict[str, Any] = {}
        _move_run(r, pending["node"], note or pending.get("reason"), by, moved,
                  granted=pending)
        out.update(forced=moved, move_request={**pending, "decision": "approved"})
        return out
    decided = {**pending, "decision": "denied", "decided_by": by,
               "decided_reason": note, "decided_at": _iso(r.now)}
    r.state[MOVE_REQUEST] = decided
    r.emit("move_denied", request=pending.get("id"), node=pending.get("node"), by=by,
           reason=note or None)
    out.update(move_request=decided)
    return out

# -- time and probes ---------------------------------------------------------


def default_probe_runner(probe: Any, cwd: str, timeout: float = 60.0,
                         env: Optional[Dict[str, str]] = None) -> Tuple[int, str]:
    """Run a wait's or monitor's probe in ``cwd``: ``(exit code, output)``.
    The daemon clock's runner (own process group, killed whole on timeout);
    ``env`` is added to the process environment -- values reach a probe only
    that way."""
    try:
        from ..daemon.cflow2_clock import run_probe
    except ImportError:  # pragma: no cover - a runtime without the daemon
        run_probe = None
    if run_probe is not None:
        return run_probe(probe, cwd, timeout, env=env)
    full = request_context.environ()
    full.update(env or {})
    cmd = expand_argv(probe, full) if isinstance(probe, list) else str(probe)
    cmd, shell = shell_command(cmd)
    try:
        proc = subprocess.run(cmd, shell=shell, cwd=cwd, capture_output=True,
                              text=True, timeout=timeout, env=full)
    except subprocess.TimeoutExpired:
        return 124, "probe timed out"
    except OSError as exc:
        return 127, str(exc)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _takes_env(fn: Callable[..., Any]) -> bool:
    import inspect

    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "env" in params or any(p.kind == p.VAR_KEYWORD for p in params.values())


def _input_env(r: Run) -> Dict[str, str]:
    """The run's start inputs (``data.inputs``) as ``CFLOW_IN_<NAME>``.

    A command reads a run value from the environment only, and a start input
    is what a spawner fills (the daemon's ``cflow_inputs``), so without this
    an argv such as ``$CFLOW_IN_JOB`` expanded to nothing (claunch-b847d). A
    param of the same name overrides it, and an input too
    large for the environment is left out like a top-level ``data`` value."""
    env: Dict[str, str] = {}
    for name, value in ((r.state.get("data") or {}).get("inputs") or {}).items():
        text = _env_text(value)
        if len(text) <= 64 * 1024:
            env[_env_name(name)] = text
    return env


def _value_env(r: Run, iid: Optional[str]) -> Dict[str, str]:
    """``CFLOW2_*``, ``CFLOW_IN_*`` (the start inputs, overlaid by the params)
    and ``CFLOW_DATA_*`` (top-level data, scalars as text, the rest as JSON)
    for a probe.

    ``CLAUNCH_SCRATCH`` is always present, empty when the driver has no
    scratch directory: the probe starts from the process environment (a copy
    of the daemon's, by way of ``engine_env``), and leaving the key out let a
    daemon that was itself started inside a session hand that session's
    scratch to every probe. The same reason ``SESSION_ENV`` is written
    unconditionally (claunch-6i9b3.1)."""
    session = _probe_session(r)
    env = {"CFLOW2_RUN": str(r.state.get("run_id") or ""),
           "CFLOW2_SCOPE": str(r.state.get("scope") or ""),
           store_mod.SESSION_ENV: session,
           SCRATCH_ENV: _session_scratch(session)}
    rnd = _trigger_round(r)
    if rnd is not None:
        # The round the run is in, for a probe that compares it with a
        # record of its own (gate plan-waiting, claunch-r3j1o.1).
        env["CFLOW2_ROUND"] = str(rnd)
    env.update(_input_env(r))
    params: Dict[str, Any] = dict(r.state.get("params") or {})
    if iid and iid in r.inst:
        params.update(r.env(iid).get("params") or {})
        env["CFLOW2_INSTANCE"] = iid
    for name, value in params.items():
        env[_env_name(name)] = _env_text(value)
    for name, value in (r.state.get("data") or {}).items():
        text = _env_text(value)
        if len(text) <= 64 * 1024:
            env[_data_env_name(name)] = text
    return env


def _session_scratch(session: str) -> str:
    """The session's own scratch directory, when it has one.

    A probe runs with the daemon's environment plus what :func:`_value_env`
    gives it, and the daemon has no session's ``CLAUNCH_SCRATCH``: a probe
    that names ``$CLAUNCH_SCRATCH`` expanded it to the empty string, so
    ``claunch gate targeted-done --done "$CLAUNCH_SCRATCH/…"`` asked about
    ``""`` and answered ``cannot tell`` (2) without a word. A round's
    tests-wait then counted three of those (90 s) and went ``undecidable``
    while its targeted run was still going (claunch-6i9b3).

    Only this one variable is added. A probe given the session's whole
    environment would start depending on values no gate promises, and the
    next session without them would fail somewhere else. A session whose
    directory is not on disk gets the empty string rather than a path that
    would not write -- the gate's probe still cannot tell, and now says why,
    and the empty value also overwrites any ``CLAUNCH_SCRATCH`` the daemon's
    own process carries (:func:`_value_env`).
    """
    if not session:
        return ""
    from ..daemon import paths as daemon_paths

    try:
        scratch = daemon_paths.session_scratch_dir(session)
        return str(scratch) if scratch.is_dir() else ""
    except (OSError, ValueError):
        return ""


def _probe_session(r: Run) -> str:
    """The session a probe acts as: the run's driver. The daemon's clock runs
    probes, and its own ``CLAUNCH_SESSION`` is whatever terminal started it
    -- one name for every run on the machine. A gate that asks "which
    checkout is mine" (``tools/landed_check.py`` through
    ``cflow.checkout.own_checkout``) would measure that session's tree, or
    the run's cwd on master, and answer exit 2 for a tip that landed
    (claunch-4zc51.1.4; v1's ``engine.probe_env`` fixed the same in
    claunch-04ru). An unmanaged run names nobody: the blank value overrides
    the daemon's when the runner merges ``env`` over ``os.environ``, and
    ``state.current_scope`` reads a blank as unset."""
    driver = str(r.state.get("driver") or "").strip()
    if driver:
        return driver
    scope = str(r.state.get("scope") or "").strip()
    return "" if scope in ("", store_mod.DEFAULT_SCOPE) else scope


def _run_probe(r: Run, iid: Optional[str], runner: ProbeRunner, probe: Any) -> Any:
    """Run one probe: value references become environment variable
    references (as in verify), the values go in ``env``."""
    problems = shell_ref_problems(probe, "probe")
    if problems:
        return (127, "; ".join(problems))
    cmd = _shell_command(probe) if isinstance(probe, str) else probe
    try:
        if _takes_env(runner):
            try:
                return runner(cmd, str(r.store.cwd), env=_value_env(r, iid))
            except TypeError:
                pass  # a wrapper passing **kwargs on to a runner without env
        return runner(cmd, str(r.store.cwd))
    except Exception as exc:  # noqa: BLE001 - a broken probe is an undecided one
        return (127, f"probe could not run: {exc}")


def _probe_ok(result: Any) -> Tuple[bool, Any]:
    if isinstance(result, bool):
        return result, None
    if isinstance(result, tuple) and result:
        return result[0] == 0, (result[1] if len(result) > 1 else None)
    if isinstance(result, int):
        return result == 0, None
    if isinstance(result, dict):
        return bool(result.get("ok")), result.get("output")
    return bool(result), None


#: The session scratch directory a probe is given (see :func:`_session_scratch`).
#: Named here so the gate that reads it and this module agree on one spelling.
SCRATCH_ENV = "CLAUNCH_SCRATCH"

PROBE_HOLDS = "holds"
PROBE_NOT_YET = "not_yet"
PROBE_UNDECIDED = "undecided"
#: Consecutive undecided probe results after which a wait gives up.
DEFAULT_UNDECIDED_MAX = 3
OUTCOME_UNDECIDABLE = ir.OUTCOME_UNDECIDABLE


def _probe_verdict(result: Any) -> Tuple[str, Any, Any]:
    """A wait probe's result: exit 0 holds, exit 1 not yet, anything else
    (a command that could not tell: 2, 124 timeout, 127 not found ...) is
    undecided. ``(verdict, output, exit)``."""
    if isinstance(result, bool):
        return (PROBE_HOLDS if result else PROBE_NOT_YET), None, None
    code: Any = None
    output: Any = None
    if isinstance(result, tuple) and result:
        code, output = result[0], (result[1] if len(result) > 1 else None)
    elif isinstance(result, int):
        code = result
    elif isinstance(result, dict):
        if result.get("undecided"):
            return PROBE_UNDECIDED, result.get("output"), result.get("exit")
        return (PROBE_HOLDS if result.get("ok") else PROBE_NOT_YET), result.get("output"), None
    else:
        return (PROBE_HOLDS if result else PROBE_NOT_YET), None, None
    if code == 0:
        return PROBE_HOLDS, output, code
    if code == 1:
        return PROBE_NOT_YET, output, code
    return PROBE_UNDECIDED, output, code


def _probing(node: ir.Node) -> bool:
    """A wait the clock measures: one ``probe`` or a list of ``checks``."""
    return bool(node.get("probe") or node.get("checks"))


def _run_wait_probe(r: Run, iid: str, runner: ProbeRunner, node: ir.Node) -> Any:
    """A wait's measurement: its probe's result, or for ``checks`` every
    item's verdict (``{"checks": [...]}``)."""
    if not node.get("checks"):
        return _run_probe(r, iid, runner, node.get("probe"))
    items = []
    for c in node.get("checks") or []:
        verdict, output, code = _probe_verdict(_run_probe(r, iid, runner, c.get("probe")))
        items.append({"id": c.get("id"), "describe": c.get("describe") or None,
                      "verdict": verdict, "exit": code,
                      "output": _tail(output if isinstance(output, str) else ""),
                      "measured_at": store_mod.utcnow()})
    return {"checks": items}


def _checks_verdict(items: List[Dict[str, Any]]) -> Tuple[str, Any]:
    """All items hold -> holds; any undecided -> undecided (its exit);
    otherwise not yet."""
    if all(i.get("verdict") == PROBE_HOLDS for i in items):
        return PROBE_HOLDS, None
    for i in items:
        if i.get("verdict") == PROBE_UNDECIDED:
            return PROBE_UNDECIDED, i.get("exit")
    return PROBE_NOT_YET, None


#: How often a probed wait that is still not satisfied repeats its journal
#: line when the probe's answer has not changed. The first poll and every
#: change of answer are always written; this keeps a long window whose probe
#: keeps saying the same thing visible without one line per poll.
PROBE_WAITING_EVERY = 30


def _note_waiting(r: Run, iid: str, node: ir.Node, frame: Dict[str, Any],
                  code: Any, output: Any) -> None:
    """Journal that a probed wait ran and is still not satisfied.

    A probe that answers "not yet" (exit 1) used to leave no trace at all:
    the clock polled it every ``poll`` seconds for the whole ``seconds``
    window -- measured as 122 polls over 15 hours on run
    ``20261109-092719-40e846`` -- and the journal, the dashboard and
    ``flow_status`` all showed a run that was simply waiting, with no line
    saying what the probe had answered (gds6-4f38). The verdict that stops
    the wait (``probe_undecided``, ``checks_passed``) is journaled elsewhere;
    this is its missing opposite.

    The line is written on the first poll, whenever the answer changes (a
    different sentence, a different checkout), and every
    :data:`PROBE_WAITING_EVERY`-th poll, so a silent window stays readable in
    the journal without a line per poll.
    """
    text = _tail(output if isinstance(output, str) else "")
    polls = int(frame.get("polls") or 0)
    if text == frame.get("waiting_output") and polls % PROBE_WAITING_EVERY:
        return
    frame["waiting_output"] = text
    r.emit("probe_waiting", node=node.id, instance=iid, exit=code,
           polls=polls, output=text)


def _plan_waits(r: Run) -> "set[str]":
    """The instances of ``r`` waiting on the plan-waiting gate
    (:func:`ir.is_plan_wait`, shared with the rail in ``daemon/cflow2_web``).

    A decision saved in the pane answers that gate, so these waits are the
    ones a ``probe_now`` pass asks again instead of at their next poll
    (:func:`wait_tick`'s ``probe_now``)."""
    out = set()
    for iid, inst in r.inst.items():
        if inst.get("await") != AW_WAIT:
            continue
        if ir.is_plan_wait(r.chart.node(inst["node"])):
            out.add(iid)
    return out


def _probe_due(r: Run, iid: str, force: Optional[Any] = None) -> bool:
    """Whether ``iid``'s probe is asked at ``r.now``. ``force`` names the
    instances the caller asked to measure now whatever their poll interval
    (a plan wait whose decision was just saved, :func:`wait_tick`)."""
    inst = r.inst[iid]
    node = r.chart.node(inst["node"])
    if inst.get("await") != AW_WAIT or not _probing(node):
        return False
    if force is not None and iid in force:
        return True
    poll = _poll_interval(node, inst["frame"])
    last = inst["frame"].get("last_poll")
    return last is None or r.now - last >= poll


def _due_probes(r: Run, force: Optional[Any] = None) -> Dict[str, Any]:
    """``{instance: probe}`` for every wait whose probe is due at ``r.now``."""
    if r.status not in LIVE_STATUSES:
        return {}
    return {iid: r.node_of(iid) for iid in r.inst if _probe_due(r, iid, force)}


def _one_shot_probe(node: ir.Node, seconds: Any = None) -> bool:
    """Whether a probed wait can poll only once before its deadline: plain
    numbers with ``poll`` (default 60) no shorter than ``seconds``. A paced
    poll or deadline is never one-shot (claunch-1uvx5.5)."""
    if node.get("poll_pace") or node.get("seconds_pace"):
        return False
    poll = node.get("poll")
    if seconds is None:
        seconds = node.get("seconds")
    poll = 60 if poll is None else poll
    if not isinstance(poll, (int, float)) or not isinstance(seconds, (int, float)):
        return False
    return poll >= seconds


def _tick_time(r: Run, probe_runner: Optional[ProbeRunner] = None,
               probe_results: Optional[Dict[str, Any]] = None, *,
               force_probes: Optional[Any] = None) -> int:
    """Fire everything due at ``r.now``; returns how many things moved.

    Probes come either from ``probe_results`` (``{instance: result}``, run
    by the caller before it took the lock -- :func:`wait_tick`) or, when only
    ``probe_runner`` is given, are run here. ``force_probes`` names the
    instances whose probe counts as due whatever its poll interval."""
    if _halted(r):
        return 0  # a halt stops the clock's moves too
    moved = 0
    if _lost_verifies(r):
        moved += 1
    moved += _retry_release_pending(r)
    for _ in range(1000):
        fired = False
        for iid in sorted(r.inst, key=lambda k: int(k.rsplit("@", 1)[1])):
            if iid not in r.inst:
                continue
            inst = r.inst[iid]
            node = r.chart.node(inst["node"])
            frame = inst["frame"]
            if node.type == ir.T_TIMEOUT and frame.get("phase") == "body" \
                    and frame.get("deadline") is not None and r.now >= frame["deadline"]:
                frame["phase"] = "else"
                _cancel_children(r, iid, "timeout")
                if node.get("else_child"):
                    _enter_child(r, iid, node.get("else_child"), "else")
                else:
                    _complete(r, iid, ir.OUTCOME_TIMEOUT, {"seconds": _frame_seconds(r, iid, node)})
                fired = True
                break
            if inst.get("await") == AW_LIMIT and frame.get("visit_limit") \
                    and frame.get("release_at") is not None and r.now >= frame["release_at"]:
                # nobody answered a visit_hold in time (claunch-fb1ej): its
                # timeout applies the release
                _visit_release(r, iid, "timeout")
                fired = True
                break
            if inst.get("await") == AW_LIMIT and not frame.get("visit_limit") \
                    and frame.get("release_at") is not None and r.now >= frame["release_at"]:
                # nobody answered a loop's limit_hold in time (claunch-1ltj1)
                _loop_release(r, iid, "timeout")
                fired = True
                break
            if inst.get("await") == AW_CHOOSE and frame.get("held") \
                    and r.now >= _held_opens(r, node, frame["held"]):
                if _release_hold(r, iid, node):
                    fired = True
                    break
            if inst.get("await") == AW_RESOURCE and _mutex_tick(r, iid, node):
                fired = True
                break
            if inst.get("await") == AW_AWAIT and frame.get("due") is not None \
                    and r.now >= frame["due"]:
                _await_timeout(r, iid)
                fired = True
                break
            if inst.get("await") == AW_CALL and frame.get("no_driver") \
                    and acting_session(r.state):
                # an invoke entered before this nested run had a driver (its
                # call waited for a fork): it starts now (2.17.1)
                frame.pop("no_driver", None)
                inst["await"] = None
                _en_invoke(r, iid, node)
                fired = True
                break
            if inst.get("await") == AW_WAIT and node.get("until") is not None:
                if _until_step(r, iid, node):
                    fired = True
                    break
                continue
            if inst.get("await") == AW_WAIT:
                due = frame.get("due")
                # A probed wait whose deadline passed before its probe was
                # ever asked -- the clock's pass reached this run later than
                # ``seconds`` after entry (one pass runs every slot's probes in
                # turn) -- applies the answer in hand first: a timeout says
                # "no 0 within seconds", which an unasked probe has not said.
                # Only the first poll, only when this tick measured it, and only
                # for a one-shot probe -- ``poll`` no shorter than ``seconds``,
                # so a second poll never fits before the deadline (claunch-1uvx5.5:
                # improv-worker-v2's merge-measure, landing-channel, workspace
                # and landed rechecks). A polling wait (poll < seconds) keeps
                # its deadline as it was: a late pass ends it as timeout.
                first_poll = (due is not None and r.now >= due and _probing(node)
                              and not node.get("checks")
                              and _one_shot_probe(node, _frame_seconds(r, iid, node))
                              and not int(frame.get("polls") or 0)
                              and ((probe_results is not None and iid in probe_results)
                                   or (probe_runner is not None and probe_results is None))
                              and _probe_due(r, iid, force_probes))
                if due is not None and r.now >= due and not first_poll:
                    if _probing(node):
                        # with a probe, seconds is the upper bound (doc 2.3, wait)
                        value = {"seconds": _frame_seconds(r, iid, node),
                                 "polls": int(frame.get("polls") or 0)}
                        # The last "not yet" answer (exit 1) and its output
                        # tail, so a one-shot probe whose 1 is a verdict
                        # (claunch-1uvx5.5: improv-worker-v2's merge-measure)
                        # hands the output to the step that acts on it.
                        if not node.get("checks") and "waiting_output" in frame:
                            value["exit"] = 1
                            value["output"] = frame.get("waiting_output")
                        if node.get("checks"):
                            value["checks"] = frame.get("checks")
                            r.emit("checks_expired", node=node.id, instance=iid,
                                   checks=frame.get("checks"))
                        _complete(r, iid, ir.OUTCOME_TIMEOUT, value)
                    else:
                        waited = frame.get("pause", _frame_seconds(r, iid, node))
                        _backoff_fired(r, iid, node)
                        value = {"waited": waited}
                        if frame.get("parked"):
                            value["unparked"] = frame.get("unparked") or True
                        _complete(r, iid, ir.OUTCOME_OK, value)
                    fired = True
                    break
                have = probe_results is not None and iid in probe_results
                if _probing(node) and (have or (probe_runner is not None
                                                and probe_results is None)):
                    if _probe_due(r, iid, force_probes):
                        frame["last_poll"] = r.now
                        result = probe_results.pop(iid) if have else \
                            _run_wait_probe(r, iid, probe_runner, node)
                        checks = result.get("checks") if isinstance(result, dict) \
                            and node.get("checks") else None
                        if checks is not None:
                            frame["checks"] = checks
                            verdict, code = _checks_verdict(checks)
                            output = None
                        else:
                            verdict, output, code = _probe_verdict(result)
                        frame["polls"] = int(frame.get("polls") or 0) + 1
                        if node.get("poll_pace"):
                            _poll_step_after(frame, json.dumps(
                                [code, _tail(output if isinstance(output, str) else "")]
                                if checks is None else checks,
                                sort_keys=True, ensure_ascii=False, default=str))
                        if verdict == PROBE_HOLDS:
                            frame["undecided"] = 0
                            if checks is not None:
                                r.emit("checks_passed", node=node.id, instance=iid,
                                       checks=checks)
                                _complete(r, iid, ir.OUTCOME_OK, {"checks": checks})
                            else:
                                value = {"output": output}
                                if frame.get("woken"):
                                    value["woken"] = frame.get("woken")
                                _complete(r, iid, ir.OUTCOME_OK, value)
                            fired = True
                            break
                        if frame.get("woken"):
                            # a matching message arrived and the probe, run
                            # once more for it, does not hold (claunch-az237.16)
                            frame["undecided"] = 0
                            value = {"woken": frame.get("woken"), "exit": code,
                                     "output": output}
                            if checks is not None:
                                value["checks"] = checks
                            _complete(r, iid, ir.OUTCOME_WOKEN, value)
                            fired = True
                            break
                        if verdict == PROBE_UNDECIDED:
                            frame["undecided"] = int(frame.get("undecided") or 0) + 1
                            limit = int(node.get("undecided_max") or DEFAULT_UNDECIDED_MAX)
                            r.emit("probe_undecided", node=node.id, instance=iid, exit=code,
                                   count=frame["undecided"], max=limit,
                                   output=_tail(output if isinstance(output, str) else ""))
                            if frame["undecided"] >= limit:
                                value = {"exit": code, "output": output,
                                         "undecided": frame["undecided"]}
                                if checks is not None:
                                    value["checks"] = checks
                                _complete(r, iid, OUTCOME_UNDECIDABLE, value)
                                fired = True
                                break
                        else:
                            frame["undecided"] = 0
                            _note_waiting(r, iid, node, frame, code, output)
            if inst.get("await") == AW_PAUSE and r.now >= float(frame.get("resume_at") or 0):
                inst["await"] = None
                _loop_iterate(r, iid)
                fired = True
                break
        if not fired and _expire_asks(r):
            fired = True
        if not fired and _gate_sweep(r):
            fired = True
        if not fired:
            break
        moved += 1
    return moved


def _lost_verifies(r: Run) -> bool:
    """A verify that has not come back well past its own timeout ran in a
    process that went away: the task is active again (``verify_failed``,
    ``lost``); a delegation's result counts as invalid."""
    moved = False
    for iid, inst in list(r.inst.items()):
        v = inst["frame"].get("verify") if inst.get("await") == AW_VERIFY else None
        if not v or v.get("passed"):
            continue
        if r.now > float(v.get("started_at") or 0) + float(v.get("timeout") or 0) \
                + VERIFY_LOST_GRACE:
            inst["frame"].pop("verify", None)
            inst["await"] = AW_TASK
            inst["frame"]["last_verify"] = {"exit": None, "why": "lost", "tail": "",
                                            "command": None}
            r.emit("verify_failed", node=inst["node"], instance=iid, lost=True,
                   tail="the verify never reported back (its process went away)")
            moved = True
    for rec in (r.state.get("delegations") or {}).values():
        v = rec.get("verify") if rec.get("status") == "verifying" else None
        if v and r.now > float(v.get("started_at") or 0) + float(v.get("timeout") or 0) \
                + VERIFY_LOST_GRACE:
            rec.pop("verify", None)
            rec["status"] = v.get("before") or "pending"
            r.emit("verify_failed", delegation=rec["id"], node=rec["node"], lost=True)
            _reject(r, rec, ["the verify of the delegated tasks never reported back"])
            moved = True
    return moved


#: State key of each ``wait.seconds`` fibonacci pace's step (claunch-az237.16),
#: by :func:`node_key`: how many times in a row the wait ended ``timeout``.
#: Any other outcome starts it over -- the next window is the base one.
WAIT_SECONDS_STEPS = "wait_seconds_steps"


def _seconds_step_after(r: Run, node: ir.Node, outcome: str) -> None:
    steps = r.state.setdefault(WAIT_SECONDS_STEPS, {})
    key = node_key(node)
    if outcome == ir.OUTCOME_TIMEOUT:
        steps[key] = int(steps.get(key) or 0) + 1
    else:
        steps.pop(key, None)


def _wake_senders(r: Run, node: ir.Node) -> List[str]:
    """The handles ``wait.wake.from`` names now: a handle as written,
    ``landing-owner`` as the run's last routed landing request's owner,
    ``parent`` as the driver's parent. A word with no session behind it
    names nobody."""
    out: List[str] = []
    for word in (node.get("wake") or {}).get("from") or []:
        if word == "landing-owner":
            owner = str(((r.state.get("landing_request") or {}).get("owner")) or "")
            if owner:
                out.append(owner)
        elif word == "parent":
            parent = driver_parent_of(r.state)
            if parent:
                out.append(parent)
        else:
            out.append(word)
    return out


def wake_matches(r: Run, node: ir.Node, msg: Dict[str, Any]) -> bool:
    """Whether a delivered mesh message ``{from, type, body}`` ends ``node``'s
    wait (``wait.wake``): its type is one of ``types``, its sender one of
    ``from``, or its first line carries a signal named in ``signals``.

    A typed signal follows a declared ``from`` (claunch-az237.27): with both
    declared, the signal counts only from a sender ``from`` names, so a first
    line someone else wrote cannot pick the branch (``landing: decline`` opens
    the rework path). ``from`` declared but naming no live session narrows the
    signal to nobody — the same reading the sender test already has, and the
    wait still measures through its probe. With no ``from`` the signal keeps
    its sender-blind reading. The predicate lives in
    :func:`_wake_signal_accepted` because :func:`mesh_wake` records
    ``woken.signal`` by the same rule — a ``types`` match reaches that path
    without passing through this function."""
    wake = node.get("wake") or {}
    kind = str(msg.get("type") or "").strip().lower()
    if kind and kind in (wake.get("types") or []):
        return True
    sender = str(msg.get("from") or "").strip()
    narrowed = bool(wake.get("from"))
    senders = _wake_senders(r, node) if narrowed else []
    signal = _wake_signal_accepted(msg, wake, senders)
    if signal and signal in (wake.get("signals") or []):
        return True
    return bool(sender) and sender in senders


#: The first line of a mesh message that carries a typed signal
#: (claunch-az237.20): ``landing: rebase <sha>``. The leader writes it and the
#: engine reads it, so which branch a notice sends the worker to is decided by
#: the notice's own first word rather than by an agent reading the prose that
#: follows. The rest of the line (a tip, a merge sha) is the agent's to read;
#: only the word moves the run.
WAKE_SIGNAL_RE = re.compile(r"^\s*landing:\s*([A-Za-z][A-Za-z0-9_-]*)\b", re.IGNORECASE)


def wake_signal(msg: Dict[str, Any]) -> Optional[str]:
    """The typed signal in ``msg``'s first line, lowercased; ``None`` when the
    message carries none (an older free-text notice, or a message with no
    body)."""
    body = msg.get("body")
    if not body:
        return None
    first = str(body).partition("\n")[0]
    hit = WAKE_SIGNAL_RE.match(first)
    return hit.group(1).lower() if hit else None


def _wake_signal_accepted(msg: Dict[str, Any], wake: Dict[str, Any],
                          senders: List[str]) -> Optional[str]:
    """The typed signal ``msg`` carries when ``wake`` counts it
    (claunch-az237.27): a declared ``from`` narrows the signal to the senders
    it names. One predicate for both readings — whether the signal wakes the
    wait (:func:`wake_matches`) and whether it is recorded as ``woken.signal``
    (:func:`mesh_wake`). Written once on purpose: two copies of the rule
    drift, and the recording path is the one a ``types`` match reaches without
    the matching path's help."""
    signal = wake_signal(msg)
    if not signal or not wake.get("from"):
        return signal
    sender = str(msg.get("from") or "").strip()
    return signal if sender and sender in senders else None


#: ``(session, since) -> [message dicts]`` -- the messages typed into
#: ``session`` at or after ``since`` (an ISO timestamp from
#: :func:`..store.utcnow`), oldest first, read from the mesh's record;
#: ``None`` when nothing can read it (a run driven from the CLI, a test that
#: installs no record), and a wait entered then looks nothing up. The daemon
#: wires it to ``MeshManager.wake_history`` at start-up, the way
#: :data:`WITHDRAW_FN` is the door for notices. Added for claunch-gbja0.
WAKE_HISTORY_FN: Optional[Callable[..., Any]] = None

#: How far back :func:`_wake_on_entry` may look: its window is the run's own
#: last change, and this caps it so a run that idled for a day does not wake
#: on yesterday's notices the agent has long since read.
WAKE_ENTRY_MAX_AGE = 3600.0


def _wake_on_entry(r: Run, iid: str, node: ir.Node) -> None:
    """A wait entered *after* its answer arrived still wakes on it
    (claunch-gbja0).

    A ``wait.wake`` wait is woken by a message typed into the driver while the
    instance is awaiting (:func:`mesh_wake`). A message that arrives while the
    run is still finishing the step that asks for the answer is delivered
    before the wait exists, and that delivery had nobody to wake: the run then
    waited out every window and stood on its loop limit (six runs on
    2026-11-27, claunch-mwr5d). The rejected alternative was to keep unmatched
    deliveries as pending wakes in the run state; this looks the answer up in
    the message record at entry instead, and applies the same
    :func:`wake_matches` the delivery path applies.

    The window opens at the run's last change (``state["updated"]``, still the
    previous commit's stamp while this entry is being written): that is the
    moment the run last did anything, so a message that arrived after it
    arrived while the current step was running and the agent has not been
    given a step since. Two consequences worth knowing:

    * A commit made *while the agent works* (a deadline, a queued trigger,
      an acceptance recheck) moves the window forward, so a message that
      arrived before that commit is out of it. The window is therefore the
      run's last change, not the request that caused the wait, and a run can
      miss a message in that gap -- narrower than the bug it fixes, not gone.
    * A wait entered again (a window that timed out, the agent answering
      "wait") has committed since the message it last consumed, so the same
      message does not wake it twice.

    Nothing is stored: the lookup reads the record each time, and the only
    thing written is the frame's ``woken`` -- the same one a delivery writes,
    signal included: a wait that declares ``from`` records ``woken.signal``
    only from a sender it names, by :func:`_wake_signal_accepted`, exactly as
    :func:`mesh_wake` does (claunch-az237.27). A ``types`` match from a
    stranger therefore reaches this path without a signal, as it does on
    delivery.
    """
    fn = WAKE_HISTORY_FN
    if fn is None:
        return
    session = driver_of(r.state) or store_mod.session_of(r.store.scope)
    since = str(r.state.get("updated") or r.state.get("started") or "")
    if not session or not since:
        return
    started = _ts_epoch(since)
    if started is not None and r.now - started > WAKE_ENTRY_MAX_AGE:
        since = store_mod.utcnow()  # nothing before the cap is looked at
    try:
        msgs = fn(session, since)
    except Exception as exc:  # noqa: BLE001 - a lookup, never the run's outcome
        r.emit("wait_wake_lookup_failed", node=node.id, instance=iid, error=str(exc))
        return
    hit = next((m for m in msgs or [] if wake_matches(r, node, m)), None)
    if hit is None:
        return
    woken = {"id": hit.get("id"), "from": hit.get("from"),
             "type": hit.get("type"), "at": store_mod.utcnow()}
    wake = node.get("wake") or {}
    signal = _wake_signal_accepted(
        hit, wake, _wake_senders(r, node) if wake.get("from") else [])
    if signal:
        woken["signal"] = signal
    frame = r.inst[iid]["frame"]
    frame["woken"] = woken
    frame["last_poll"] = None  # measure on the next pass
    r.emit("wait_woken", node=node.id, instance=iid, why="entry", **woken)


def mesh_wake(msgs: List[Dict[str, Any]], now: Optional[float] = None, *,
              cwd: Optional[str] = None, scope: Optional[str] = None) -> List[str]:
    """Mesh messages ``[{id, from, type, body}]`` were delivered to this run's
    driver (claunch-az237.16). Every probing wait with ``wake`` that one of
    them matches is marked woken and its probe made due now: the clock's next
    pass measures once more and the wait finishes ``ok`` if the probe holds,
    ``woken`` otherwise. A message's typed signal is recorded with the woken
    frame (``woken.signal``) so the definition branches on it
    (claunch-az237.20), by the same sender predicate ``wake_matches`` uses
    (claunch-az237.27) -- a ``types`` match from outside ``from`` wakes the
    wait without carrying a signal, so it cannot pick the branch. Returns the
    instances marked; reads without the lock and writes only when one
    matches."""
    st = RunStore(cwd, scope)
    if not st.exists() or not msgs:
        return []
    try:
        state = st.load_state()
    except StoreError:
        return []
    if state.get("status") not in LIVE_STATUSES:
        return []
    if not any(inst.get("await") == AW_WAIT for inst in (state.get("inst") or {}).values()):
        return []
    marked: List[str] = []

    def op(r: Run) -> None:
        for iid, inst in list(r.inst.items()):
            if inst.get("await") != AW_WAIT:
                continue
            node = r.chart.node(inst["node"])
            if not node.get("wake") or inst["frame"].get("woken"):
                continue
            hit = next((m for m in msgs if wake_matches(r, node, m)), None)
            if hit is None:
                continue
            woken = {"id": hit.get("id"), "from": hit.get("from"),
                     "type": hit.get("type"), "at": store_mod.utcnow()}
            wake = node.get("wake") or {}
            signal = _wake_signal_accepted(
                hit, wake, _wake_senders(r, node) if wake.get("from") else [])
            if signal:
                woken["signal"] = signal
            inst["frame"]["woken"] = woken
            inst["frame"]["last_poll"] = None  # measure on the next pass
            r.emit("wait_woken", node=node.id, instance=iid, **woken)
            marked.append(iid)

    _mutate(cwd, scope, now, op)
    return marked


def wake_parked(since: float, now: Optional[float] = None, *, cwd: Optional[str] = None,
                scope: Optional[str] = None) -> List[str]:
    """End, once, every parked ``wait`` (``wait.park``) entered before
    ``since`` -- the start of this daemon boot (claunch-2ybw3.3). A parked
    pause ends only when another branch of its race wins, and what would
    have made it win (a message typed into the driver) may have been lost
    while the daemon was down; ending it lets the run look again. A pause
    with a timer (``wait.backoff`` included) keeps its due time. Returns
    the instances woken; reads without the lock and writes only when one
    is there."""
    st = RunStore(cwd, scope)
    if not st.exists():
        return []

    def due(state: Dict[str, Any]) -> List[str]:
        out = []
        for iid, inst in (state.get("inst") or {}).items():
            frame = inst.get("frame") or {}
            if inst.get("await") == AW_WAIT and frame.get("parked") \
                    and frame.get("due") is None \
                    and float(frame.get("entered") or 0) < float(since):
                out.append(iid)
        return out

    try:
        state = st.load_state()
    except StoreError:
        return []
    if state.get("status") not in LIVE_STATUSES or not due(state):
        return []
    woken: List[str] = []

    def op(r: Run) -> None:
        for iid in due(r.state):
            frame = r.inst[iid]["frame"]
            frame["due"] = r.now
            frame["unparked"] = "restart"
            r.emit("wait_unparked", node=r.inst[iid]["node"], instance=iid, why="restart")
            woken.append(iid)
        if woken:
            _tick_time(r)

    _mutate(cwd, scope, now, op)
    return woken


def wait_tick(now: Optional[float] = None, probe_runner: Optional[ProbeRunner] = None, *,
              cwd: Optional[str] = None, scope: Optional[str] = None,
              probe_now: bool = False) -> Dict[str, Any]:
    """Advance waits, timeouts and retry pauses that are due at ``now``.

    ``probe_runner(probe, cwd)`` runs a wait's probe (``(exit, output)``,
    bool, or ``{ok, output}``); without one only time-based waits fire.

    ``probe_now`` asks this run's plan wait to be measured once more whatever
    its poll interval says (claunch-1uvx5.11): a plan decision saved in the
    pane settles exactly that gate, and the run should not sit out the rest
    of a 30-second poll for an answer already written. Only the plan wait is
    forced -- every other probe keeps its interval, since nothing about a
    plan decision is what they measure.

    Probes are commands that can take a while, so they never run under the
    run lock (the agent's next report would wait on them): the due ones are
    read off an unlocked snapshot and run first, then the lock is taken and
    their results applied to waits that are still there and still due. A
    wait the tick itself enters gets its probe on a following round (at most
    three per call).
    """
    st = RunStore(cwd, scope)
    moved = 0
    if probe_runner is not None and st.exists():
        try:
            token = _acceptance_recheck_due(Run.load(st, now))
        except StoreError:
            token = None
        if token:
            _acceptance_job(str(st.cwd), st.scope, token, now)
    for _round in range(3):
        results: Optional[Dict[str, Any]] = None
        # One forced round only: the answer in hand is applied by the first,
        # and forcing again would ask the same probe three times.
        force = None
        if probe_runner is not None:
            snap = Run.load(st, now)
            if probe_now and _round == 0:
                force = _plan_waits(snap)
            due = _due_probes(snap, force)
            results = {iid: _run_wait_probe(snap, iid, probe_runner, wnode)
                       for iid, wnode in due.items()}

        # Not _mutate: its own time tick would apply what this call moves
        # and the count would miss it (the clock wakes the driver on it).
        with st.lock():
            r = Run.load(st, now)
            here = 0
            if r.status in LIVE_STATUSES:
                here += _tick_time(r, None, results if results is not None else {},
                                   force_probes=force)
            if r.status in LIVE_STATUSES:
                here += _tick_until(r)
            moved += here
            # The clock (no acting session) tells the driver from ``ticked``,
            # so its moves are not recorded as unseen; a session's call that
            # is not the driver's (a flow_status on another's scope) is. The
            # driver's own call clears what other callers left owed.
            _note_time_moves(r, here if _ACTOR.get() else 0)
            r.save()
        r.run_after()
        if r.deferred_error:
            raise FlowError(r.deferred_error)
        if probe_runner is None:
            break
        if not _due_probes(Run.load(st, now)):
            break
    payload = status(cwd=cwd, scope=scope, now=now, tick=False)
    payload["ticked"] = moved
    return payload


#: Delegation states a pass of the clock does nothing for. Anything else --
#: open, verifying (``_lost_verifies``), or a state this list does not know --
#: keeps the run off :func:`quiescent`.
SETTLED_DELEGATIONS = ("returned", "failed", "cancelled", "timeout", "rerouted")


def quiet_until(r: Run) -> Optional[float]:
    """Until when the clock has nothing to do for ``r`` unless something
    writes it: ``math.inf`` for no time at all, a time for the next timer
    deadline, timeout deadline or probe poll it owes, or None when a pass
    would act now (or on something this does not recognise).

    The daemon's clock skips a held or live driver's slot while this holds,
    the slot's files are unchanged and the clock owes the slot no re-nudge or
    MCP liveness check (:class:`..daemon.cflow2_clock.CflowV2Clock`,
    claunch-lrt95.8):
    a held session's run waits on a person's answer, an agent that is not
    there, or nothing at all. Everything that moves such a run is a write -- an answer
    from the CLI or the dashboard, the driver's own call once it is woken --
    and a write changes the slot's files.

    So it is a list of what a pass *would* do, each one ruled out, and it
    answers None for anything it does not recognise: a time-based await it
    cannot date (pause, a held choice's window, a batched
    option's window with records waiting, a verify that
    may be lost), an ask still being routed or with a deadline or a notice
    not yet given, a delegation not settled (a child's receipt arrives as a
    file the clock settles over :data:`..daemon.cflow2_clock.RECEIPT_SETTLE`
    seconds), a failed acceptance (rechecked), triggers, a restart a task
    node declares, a watched queue with a record still unsettled (its probe
    is checked every ``watch.every`` seconds, :func:`watch_due`) that was
    never checked, ``spec.monitors``,
    and a finished run whose next round starts by itself. A wait's timer or
    poll, a ``timeout`` block's deadline and a watched record's next check
    (:func:`watch_next_due`, claunch-lrt95.8.2.1) only bound the answer; an open
    call is quiet while its callee's files are unchanged (:func:`call_slots`,
    claunch-lrt95.8.1).
    """
    state = r.state
    if state.get("triggers"):
        return None
    if state.get("release_pending"):
        return None  # the clock retries it (docs 2.17.2), finished or not
    if r.status not in LIVE_STATUSES:
        return None if (state.get("next_round") or {}).get("auto") else math.inf
    if (state.get("acceptance") or {}).get("status") == "failed":
        return None
    if any(rec.get("status") not in SETTLED_DELEGATIONS
           for rec in (state.get("delegations") or {}).values()):
        return None
    for rec in (state.get("asks") or {}).values():
        if rec.get("status") != "open":
            continue
        if rec.get("resolution") not in (RES_HUMAN, RES_SELF) \
                or rec.get("deadline") is not None or rec.get("retry_at") is not None \
                or rec.get("notified") != rec.get("resolution"):
            return None
    if (r.chart.spec or {}).get("monitors"):
        return None
    if fork_calls_pending(state) or masked_failures_unsent(state) \
            or fork_stop_requested(state):
        return None
    due = watch_next_due(r)
    if due is None:
        return None
    calls = state.get("calls") or {}
    for inst in r.inst.values():
        frame = inst.get("frame") or {}
        node = r.chart.node(inst["node"])
        if node.type == ir.T_TIMEOUT and frame.get("phase") == "body" \
                and frame.get("deadline") is not None:
            due = min(due, float(frame["deadline"]))
        await_ = inst.get("await")
        if not await_:
            continue
        if await_ == AW_APPROVAL:
            continue
        if await_ == AW_CHOOSE and not frame.get("held"):
            # A batched option with records waiting has a window that opens
            # by time alone (interval after the oldest arrival), and the
            # clock announces it (claunch-1brxe): not quiescent.
            if any(o.get("batch") and _batch_view(r, o)["count"]
                   for o in r.chart.node(inst["node"]).get("options") or []):
                return None
            continue
        if await_ == AW_TASK and not r.chart.node(inst["node"]).get("restart"):
            continue
        if await_ == AW_WAIT and node.get("until") is None and not frame.get("woken"):
            # A timer, or a probe asked every poll interval: nothing moves it
            # before its next poll or its deadline but a write (a wake signal
            # writes ``woken``).
            when = frame.get("due")
            wait_due = math.inf if when is None else float(when)
            if _probing(node):
                last = frame.get("last_poll")
                if last is None:
                    return None
                wait_due = min(wait_due, float(last) + _poll_interval(node, frame))
            elif when is None:
                return None
            due = min(due, wait_due)
            continue
        if await_ == AW_CALL and not frame.get("no_driver") \
                and (calls.get(frame.get("call")) or {}).get("status") == CALL_OPEN:
            # The callee is its own slot, ticked on its own; its end is handed
            # to this run by a write (:func:`deliver_nested`). The clock also
            # watches the callee's files (:func:`call_slots`), for the
            # reconcile that hands over a result whose delivery was lost.
            continue
        return None
    return due


def call_slots(r: Run) -> List[Tuple[str, str]]:
    """``(cwd, scope)`` of every nested run an open call of ``r`` waits on --
    what :func:`quiet_until` leaves to a write the clock watches for."""
    out = []
    for rec in (r.state.get("calls") or {}).values():
        nested = rec.get("nested") or {}
        if rec.get("status") == CALL_OPEN and nested.get("scope"):
            out.append((str(nested.get("cwd") or r.store.cwd), str(nested["scope"])))
    return sorted(out)


def quiescent(r: Run) -> bool:
    """Whether the clock has nothing to do for ``r`` until something writes
    it, at no time at all (:func:`quiet_until` is ``math.inf``)."""
    return quiet_until(r) == math.inf


# -- spec.monitors -------------------------------------------------------------

#: How often an ``always`` monitor without ``every`` is evaluated.
DEFAULT_MONITOR_EVERY = 300.0
MON_HALT = "halt"
MON_NOTIFY = "notify"
MON_RECORD = "record"


def _monitors(r: Run) -> Dict[str, Dict[str, Any]]:
    mons = (r.chart.spec or {}).get("monitors") or {}
    return {str(k): dict(v or {}) for k, v in mons.items()}


def _monitor_probes(body: Dict[str, Any], name: str) -> Dict[str, Any]:
    probe = body.get("probe")
    if probe is None:
        return {}
    if isinstance(probe, dict):
        return {str(k): v for k, v in probe.items()}
    return {name: probe}


def _always_due(r: Run, name: str, body: Dict[str, Any]) -> bool:
    if "always" not in body:
        return False
    last = ((r.state.get("monitors") or {}).get(name) or {}).get("last")
    every = float(body.get("every") or DEFAULT_MONITOR_EVERY)
    return last is None or r.now - float(last) >= every


def _ts_epoch(ts: Any) -> Optional[float]:
    from datetime import datetime

    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        return datetime.fromisoformat(str(ts)).timestamp()
    except (TypeError, ValueError):
        return None


def _ev_matches(r: Run, ev: Dict[str, Any], spec: Dict[str, Any]) -> bool:
    """``spec`` is ``{event: target | [targets]}``; a target is a node id or
    label (``*`` any node)."""
    for kind, targets in (spec or {}).items():
        if ev.get("event") != kind:
            continue
        if targets is None:
            return True
        targets = targets if isinstance(targets, list) else [targets]
        names = {ev.get("node"), ev.get("label"), ev.get("instance")}
        node_id = ev.get("node")
        if node_id and node_id in r.chart.nodes:
            names.add(r.chart.node(node_id).label)
        if "*" in targets or names & {str(t) for t in targets}:
            return True
    return False


def _violate(r: Run, name: str, body: Dict[str, Any], kind: str,
             found: List[Dict[str, Any]], **detail: Any) -> None:
    action = str(body.get("on_violation") or MON_RECORD)
    r.emit("monitor_violation", kind=kind, monitor=name, action=action, **detail)
    if action == MON_HALT and r.status == ST_RUNNING:
        r.state["status"] = ST_WAITING
        r.state["reason"] = "monitor_violation"
    if action == MON_HALT:
        approvals = r.state.setdefault("approvals", [])
        if not any(a.get("monitor") == name for a in approvals):
            approvals.append({"kind": "monitor_violation", "monitor": name, "instance": None,
                              "opened_at": r.now})
    found.append({"monitor": name, "kind": kind, "action": action, **detail})


def monitors_tick(now: Optional[float] = None, probe_runner: Optional[ProbeRunner] = None, *,
                  cwd: Optional[str] = None, scope: Optional[str] = None,
                  journal_now: Optional[float] = None) -> List[Dict[str, Any]]:
    """Evaluate ``spec.monitors`` once (doc 8); returns the violations found
    now, each with its ``action`` (``halt`` already applied: the run is
    ``waiting_approval`` with reason ``monitor_violation``; ``notify`` is for
    the caller to deliver; ``record`` is the journal entry alone).

    ``always``: every ``every`` seconds the monitor's probes run (outside the
    lock; stdout stripped, ``None`` when the command fails) into ``$probe``
    and the expression is evaluated. Reported once per violation spell: it
    is reported again only after it held in between.

    ``within``: each journal event matching ``when`` must be followed within
    ``within`` seconds by one matching ``expect``; an expired one is a
    violation, reported once. Journal times are wall-clock, so the deadline
    is compared against ``journal_now`` (default: the real clock).
    """
    st = RunStore(cwd, scope)
    snap = Run.load(st, now)
    if snap.status not in LIVE_STATUSES:
        return []
    mons = _monitors(snap)
    if not mons:
        return []
    values: Dict[str, Dict[str, Any]] = {}
    for name, body in mons.items():
        if not _always_due(snap, name, body):
            continue
        vals: Dict[str, Any] = {}
        for pname, cmd in _monitor_probes(body, name).items():
            if probe_runner is None:
                continue
            ok, output = _probe_ok(_run_probe(snap, None, probe_runner, cmd))
            vals[pname] = (str(output).strip() if output is not None else "") if ok else None
        values[name] = vals
    wall = time.time() if journal_now is None else float(journal_now)
    journal_events = st.journal() if any("within" in b for b in mons.values()) else []
    found: List[Dict[str, Any]] = []

    def op(r: Run) -> None:
        if r.status not in LIVE_STATUSES:
            return
        mstate = r.state.setdefault("monitors", {})
        for name, body in mons.items():
            ms = mstate.setdefault(name, {})
            if "always" in body:
                if name not in values or not _always_due(r, name, body):
                    continue
                r.state.setdefault("probe", {}).update(values[name])
                ms["last"] = r.now
                error = None
                try:
                    held = expr_mod.truthy(_eval(r, None, body["always"]))
                except expr_mod.ExprError as exc:
                    held, error = False, str(exc)
                was = bool(ms.get("violated"))
                ms["violated"] = not held
                if not held and not was:
                    _violate(r, name, body, "always", found, expr=body["always"],
                             probe=values[name] or None, error=error)
                continue
            within = float(body.get("within") or 0)
            done = set(ms.get("checked") or [])
            for i, ev in enumerate(journal_events):
                if i in done or not _ev_matches(r, ev, body.get("when") or {}):
                    continue
                t0 = _ts_epoch(ev.get("ts"))
                if t0 is None:
                    done.add(i)
                    continue
                answered = any(
                    _ev_matches(r, later, body.get("expect") or {})
                    and (_ts_epoch(later.get("ts")) or 0) <= t0 + within
                    for later in journal_events[i + 1:]
                )
                if answered:
                    done.add(i)
                elif wall > t0 + within:
                    done.add(i)
                    _violate(r, name, body, "within", found, when=body.get("when"),
                             expect=body.get("expect"), within=within, since=ev.get("ts"))
            ms["checked"] = sorted(done)
    _mutate(cwd, scope, now, op)
    return found


def release_halt(monitor: Optional[str] = None, *, cwd: Optional[str] = None,
                 scope: Optional[str] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """A person resumes a run a ``halt`` monitor stopped (all of them, or one
    by name). The monitor keeps watching; a new violation halts again.
    Results that arrived during the halt (a verify that passed, a daemon
    executor's delegation result) apply now. A run that finished keeps its
    halt on record and can be released the same way."""
    def op(r: Run) -> None:
        before = list(r.state.get("approvals", []))
        r.state["approvals"] = [
            a for a in before if not (a.get("kind") == "monitor_violation"
                                      and (monitor is None or a.get("monitor") == monitor))
        ]
        if len(r.state["approvals"]) == len(before):
            raise FlowError("no monitor holds this run" if monitor is None
                            else f"monitor {monitor!r} does not hold this run")
        r.emit("selected", option="resume", kind="monitor_violation", monitor=monitor)
        _sync_waiting(r)
        if r.status in LIVE_STATUSES and not _halted(r):
            _apply_held(r)
    _mutate(cwd, scope, now, op)
    return status(cwd=cwd, scope=scope, now=now, tick=False)

def _apply_held(r: Run) -> None:
    for iid, inst in list(r.inst.items()):
        v = inst["frame"].get("verify")
        if inst.get("await") == AW_VERIFY and v and v.get("passed"):
            inst["frame"].pop("verify", None)
            n = r.node_of(iid)
            r.emit("reported", node=n.id, instance=iid, outcome=v["outcome"],
                   value=v.get("value"), text=v.get("text"), by=v.get("by"))
            _complete(r, iid, v["outcome"], v.get("value"))
    for rec in list((r.state.get("delegations") or {}).values()):
        held = rec.get("held")
        if held and rec.get("status") in OPEN_DELEGATION:
            rec.pop("held", None)
            _accept(r, rec, held["outcome"], held.get("value"), held.get("source") or "held")

# -- reading -----------------------------------------------------------------


def rule(name: str, *, cwd: Optional[str] = None, scope: Optional[str] = None,
         chart: Optional[ir.Chart] = None) -> Dict[str, Any]:
    if chart is None:
        chart = RunStore(cwd, scope).load_chart()
    rules = chart.rules or {}
    if name not in rules:
        raise FlowError(f"no rule {name!r} (rules: {', '.join(rules) or 'none'})")
    body = dict(rules[name] or {})
    out = {"rule": name, "text": body.get("text"), "why": body.get("why"),
           "deliver": body.get("deliver"), "effect": body.get("effect")}
    if body.get("when") is not None:
        out["when"] = body["when"]
    return out


def _instance_depth(inst: Dict[str, Any], iid: str) -> int:
    """How many live parents ``iid`` has inside the run (0 for a root child)."""
    depth = 0
    seen: Set[str] = {iid}
    parent = (inst.get(iid) or {}).get("parent")
    while parent and parent in inst and parent not in seen:
        seen.add(parent)
        depth += 1
        parent = (inst.get(parent) or {}).get("parent")
    return depth


def current_round(state: Dict[str, Any], chart: ir.Chart) -> Optional[int]:
    """The round a run is in, as a person reads it off the rail and the pages.

    Two workflows count rounds in two ways, and the display has to follow the
    one the definition uses. A recurring workflow (``recur``) ends its run each
    round and starts the next one, so its round is the slot's ``round``
    (:func:`_new_run`). One that does not recur (improv-worker-v2,
    perf-monitor-v2) runs its rounds as iterations of a loop inside the same
    run -- ``state["round"]`` stays 1 there -- so its round is the iteration of
    the loop its definition marked ``rounds: true`` (docs 2.3, ``loop``).
    ``None`` when neither applies: a run that has not started a round, or one
    that is finished, has no round to show, and the caller falls back to
    ``state["round"]``.

    The iteration alone is not the round: it restarts at 1 in a new instance
    of the loop (a forced move back into it) and after a count reset, and the
    instance is gone while the run settles. So the run keeps its own count
    (``state["round_seq"]``, :func:`_round_begin`) and this reads that -- it
    only grows, and it outlives the loop instance for as long as the run is
    live. A run started before the count existed has none and is read off the
    iteration as before (claunch-t9m6j.1).

    The declaration is what makes this readable. Before it (claunch-oxmso) the
    rule was "the outermost live while/until loop", which named the iteration
    of a watch loop -- ``operator-v2``'s ``service`` polls ``claunch operators
    watch`` and has no rounds at all -- so a session's rail counted its polling
    passes as rounds (claunch-oxmso.1).
    """
    if (chart.meta or {}).get("recur"):
        value = state.get("round")
        return value if isinstance(value, int) and not isinstance(value, bool) else None
    seq = state.get(ROUND_SEQ)
    if not isinstance(seq, int) or isinstance(seq, bool) or seq <= 0:
        seq = None
    inst = state.get("inst") or {}
    best: Optional[Tuple[int, int]] = None      # (depth, iteration)
    for iid, rec in inst.items():
        node_id = rec.get("node")
        try:
            node = chart.node(node_id)
        except ir.IRError:
            continue
        if node.type != "loop" or node.get("mode") not in (ir.LOOP_WHILE, ir.LOOP_UNTIL):
            continue
        if node.get("rounds") is not True:
            continue
        frame = rec.get("frame") or {}
        try:
            # ``iter`` counts from 1 and ``base`` is what a reset dropped;
            # the difference is the round number a person sees.
            iteration = int(frame.get("iter") or 0) - int(frame.get("base") or 0)
        except (TypeError, ValueError):
            continue
        if iteration <= 0:
            continue
        depth = _instance_depth(inst, iid)
        if best is None or depth < best[0] or (depth == best[0] and iteration > best[1]):
            best = (depth, iteration)
    if best is not None:
        # The run's own count wins: it does not drop when the loop instance
        # is new (a forced move) or its count was reset (claunch-t9m6j.1).
        return best[1] if seq is None else max(best[1], seq)
    if seq is not None and state.get("status") in LIVE_STATUSES:
        # The loop has ended and the run goes on (improv-worker-v2's settle is
        # the loop's ``finally``): it is still in the last round it started,
        # not in round 1 (claunch-cflow2-round-settle-finally-xoixk).
        return seq
    return None


def round_of(state: Dict[str, Any], chart: ir.Chart) -> Optional[int]:
    """The round a record or a page names: :func:`current_round`, else the
    slot's ``state["round"]``. One rule for the recorder (:func:`_trigger_round`)
    and for a performer deriving a round from the run state when the record
    itself carries none (claunch-6rjgg). ``None`` when neither applies."""
    try:
        value = current_round(state, chart)
    except Exception:  # noqa: BLE001 -- a trigger never holds the run
        value = None
    if value is None:
        value = state.get("round")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def status(*, cwd: Optional[str] = None, scope: Optional[str] = None,
           now: Optional[float] = None, tick: bool = True) -> Dict[str, Any]:
    """The run as the driver needs it: active tasks with rendered prompts,
    choices with the options their guards allow, waits, delegations."""
    st = RunStore(cwd, scope)
    idle = {"status": "idle", "scope": st.scope, "cwd": str(st.cwd),
            "note": "no cflow2 run here; start one with flow_start"}
    if not st.exists():
        return idle
    try:
        if tick:
            _reconcile_nested(st)
            with st.lock():
                r = Run.load(st, now)
                moved = _tick_time(r) if r.status in LIVE_STATUSES else 0
                owed = UNSEEN_MOVES in r.state
                _note_time_moves(r, moved)
                if moved or owed:
                    r.save()
            r.run_after()
        r = Run.load(st, now)
    except StoreError:
        # The run left this directory after the check above: the daemon
        # moved the session's run slots (relocate.move_slots) while this
        # call was reading them -- e.g. a verify job that asked for the
        # move finished first (claunch-9sd22). It is no longer here.
        if st.exists():
            raise
        return idle
    return describe(r)


def describe(r: Run) -> Dict[str, Any]:
    s = r.state
    out: Dict[str, Any] = {}
    if not s.get("parent"):
        # first key: a status reads "run #N" before anything else. A run
        # started before the key existed is the slot's next number as well.
        out[SESSION_RUN_KEY] = s.get(SESSION_RUN_KEY) or session_run_number(r.store)
    out.update({
        "run": s.get("run_id"), "workflow": s.get("workflow"), "status": s.get("status"),
        "scope": s.get("scope"), "started": s.get("started"),
        # Which run this answer is about, directory included: a command can
        # now be pointed at a run in another checkout (`cflow2 -t ... -C ...`,
        # resolved through the daemon's slot index -- claunch-q5pmp), and an
        # answer that names only the scope would not say which one it read.
        "cwd": str(r.store.cwd),
        "driver": driver_of(s) or None,
    })
    if s.get("mesh"):
        out["mesh"] = s["mesh"]
    if s.get("parent"):
        out["parent"] = s["parent"]
    inputs = (s.get("data") or {}).get("inputs")
    if inputs is not None:
        out["inputs"] = inputs
    if s.get(CONTEXT_KEY):
        out[CONTEXT_KEY] = s[CONTEXT_KEY]
    if s.get("reason"):
        out["reason"] = s["reason"]
    halts = _halted(r)
    if halts:
        out["halted"] = halts
    acc = s.get("acceptance")
    if acc:
        out["acceptance"] = {k: acc.get(k) for k in ("status", "failed", "checked_at")}
    if _col_specs(r):
        out["collections"] = _col_summary(r)
    if s.get("landing_receipts"):
        from . import landing_receipts
        out["landing_receipts"] = landing_receipts.views(s)
    if _col_specs(r) or s.get("triggers"):
        out["pending_triggers"] = len(s.get("triggers") or [])
    if s.get("round"):
        out["round"] = s["round"]
    # ``round`` is the slot's run round (recur); a run that loops its rounds
    # inside one run keeps that at 1, so the display value is its own field.
    round_now = current_round(s, r.chart)
    if round_now is not None:
        out["round_now"] = round_now
    if s.get("side"):
        out["side"] = s["side"]
    sides = (r.chart.meta or {}).get("sides") or {}
    if sides and store_mod.NESTED_SEP not in r.store.scope:
        main = store_mod.main_scope(r.store.scope)
        out["sides"] = {}
        for name, wf in sides.items():
            try:
                info = side_info(r.store.cwd, main, name)
            except StoreError:
                continue
            info["declared"] = wf
            if info["run"] is None:
                info["how"] = (f"not started: flow_start with side {name!r} (runs {wf}); "
                               f"its tools take side {name!r}")
            out["sides"][name] = info
    if s.get("status") in FINISHED_STATUSES:
        out["outcome"] = s.get("outcome")
        out["value"] = s.get("value")
        out["note"] = f"the run is {s.get('status')}"
        nxt = s.get("next_round")
        if nxt:
            out["next_round"] = nxt
            out["note"] += (
                f"; round {nxt.get('round')} is requested and the daemon starts it (recur auto)"
                if nxt.get("auto") else
                f"; round {nxt.get('round')} is requested: start it with "
                f"flow_start(workflow={s.get('workflow')!r})")
        return out
    nested_waits = [w for w in _gate_waits(s, None) if "(nested run " in w]
    if nested_waits:
        # The parent itself shows running; what holds it is inside (G2).
        out["waiting_in_nested"] = nested_waits
    tasks, choices, waits, groups, limits, asks = [], [], [], [], [], []
    verifying, visit_limits, windows = [], [], []
    for iid in sorted(r.inst, key=lambda k: int(k.rsplit("@", 1)[1])):
        inst = r.inst[iid]
        node = r.chart.node(inst["node"])
        aw = inst.get("await")
        env = r.env(iid)
        if aw == AW_TASK:
            tasks.append({
                "instance": iid, "node": node.id, "label": shown_label(r.chart, node),
                "title": node.get("title"), "prompt": _task_prompt(r, iid, node, env),
                "done_when": node.get("done_when"), "verify": node.get("verify"),
                "returns": returns_of(node), "effects": node.get("effects") or [],
                # the same frozen source the prompt above was rendered from:
                # a rule row whose text disagrees with the prompt is a row
                # the reader cannot trust (claunch-f1og0)
                "rules": rules_view(r, node, env, _src_of(r, iid)),
                "ask": node.get("ask"),
                "item": env.get("item"),
            })
            if node.get("calls"):
                tasks[-1]["calls"] = list(node.get("calls"))
            if node.get("fork_calls"):
                tasks[-1]["fork_calls"] = True
            if node.get("standby"):
                # a standing intake task: never re-nudged (claunch-trh9f.5)
                tasks[-1]["standby"] = True
            packs = _pack_calls(r)
            if packs:
                # every task may call an installed pack's procedures
                # (docs 2.12.1); the roles are judged when it calls
                tasks[-1]["pack_calls"] = packs
            if inst["frame"].get("call_result"):
                tasks[-1]["call_result"] = inst["frame"]["call_result"]
            if inst["frame"].get("last_verify"):
                tasks[-1]["last_verify"] = inst["frame"]["last_verify"]
            if node.get("restart"):
                tasks[-1]["restart"] = _restart_view(inst["frame"].get("restart"))
        elif aw == AW_VERIFY:
            v = inst["frame"].get("verify") or {}
            verifying.append({"instance": iid, "node": node.id, "label": shown_label(r.chart, node),
                              "verify": node.get("verify"), "started_at": v.get("started_at"),
                              "timeout": v.get("timeout"), "passed": bool(v.get("passed"))})
        elif aw == AW_CHOOSE:
            avail, unavail = [], []
            for opt in node.get("options") or []:
                try:
                    ok = _guard(r, iid, opt.get("guard"))
                except expr_mod.ExprError:
                    ok = False
                entry = {"name": opt["name"], "description": opt.get("description") or "",
                         **option_view(opt)}
                if opt.get("fields"):
                    entry["fields"] = opt["fields"]
                if opt.get("interval"):
                    entry["interval"] = opt["interval"]
                    if opt.get("pace"):
                        # the window the next take waits for (claunch-az237.15)
                        entry["pace"] = opt["pace"]
                        entry["interval_now"] = _option_interval(r, node, opt)
                    opens = _window_opens(r, node, opt)
                    if opens is not None and r.now < opens:
                        entry["window_opens_at"] = _iso(opens)
                    if opt.get("batch"):
                        entry["batch"] = _batch_status(r, opt, opens)
                (avail if ok else unavail).append(entry if ok else {**entry, "when": opt.get("guard")})
            choices.append({
                "instance": iid, "node": node.id, "label": shown_label(r.chart, node),
                # an entered choice keeps the text it was entered under, the
                # same rule the task row follows (claunch-f1og0)
                "prompt": _frozen_prompt(r, iid, node, env),
                "chooser": ir.chooser_name(node),
                "choosers": sorted(ir.chooser_set(node)),
                "require_reason": bool(node.get("require_reason")),
                # What the step declared about its own notice
                # (frontend.ASK_CRITERIA): a choice a person must take is a
                # notice too, and words like history-only/silent say where it
                # belongs (claunch-o1ubj).
                "criteria": [str(c) for c in (node.get("criteria") or [])
                             if isinstance(c, str)],
                "options": avail, "unavailable": unavail,
                # the node entered and started waiting on this pick then; the
                # notification's age is this stamp (claunch-l9znm.1)
                "opened_at": inst.get("entered_at"),
                # nobody has to take this door: the region around it settles
                # without it and cancels it (claunch-hbmhk). False when the
                # structure cannot prove that, so a stopping gate is never
                # drawn as a choice.
                "optional": optional_choice(r.inst, r.chart, iid),
                # when the window this choice sits in closes -- the enclosing
                # ``timeout`` node's deadline, not the choice's own (a
                # ``choose`` has none for a person). Same value the ask branch
                # carries, so one card can read one clock (claunch-pgsuo.1).
                **({"closes_at": _iso(d)} if (d := enclosing_deadline(
                    r.inst, r.chart, iid)) is not None else {}),
            })
            if node.get("quiet"):
                # the driver may take it but is never sent to it (claunch-cb3kh)
                choices[-1]["quiet"] = True
            held = inst["frame"].get("held")
            gate_view = _gate_view(s, GATE_CHOICE, iid)
            if gate_view:
                # the gate is also with the parent (claunch-vjp4y.2.1): who was
                # asked, until when, and which options it may take
                choices[-1]["gate"] = gate_view
            if held:
                held_opens = _held_opens(r, node, held)
                choices[-1]["held"] = {**held, "opens_at": _iso(held_opens)}
                windows.append({"instance": iid, "node": node.id, "label": shown_label(r.chart, node),
                                "option": held.get("option"),
                                "opens_at": _iso(held_opens)})
        elif aw == AW_WAIT:
            waits.append({
                "instance": iid, "node": node.id, "kind": "wait",
                "describe": node.get("describe"), "probe": node.get("probe"),
                "poll": node.get("poll"), "seconds": _frame_seconds(r, iid, node),
                "due": inst["frame"].get("due"), "polls": inst["frame"].get("polls", 0),
                # what the probe last answered while the wait went on
                # (gds6-4f38): a wait that has been polled for hours says why
                "last_output": inst["frame"].get("waiting_output"),
            })
            if node.get("wake"):
                # what ends it early (claunch-az237.16), and whether it has
                waits[-1]["wake"] = node.get("wake")
                if inst["frame"].get("woken"):
                    waits[-1]["woken"] = inst["frame"].get("woken")
            if node.get("poll_pace"):
                # the interval to the next poll (claunch-az237.15)
                waits[-1]["poll_pace"] = node.get("poll_pace")
                waits[-1]["poll_now"] = _poll_interval(node, inst["frame"])
            # this pause's own length (wait.backoff) or no timer at all
            # (wait.park): claunch-2ybw3.3
            if inst["frame"].get("pause") is not None and node.get("backoff"):
                waits[-1]["pause"] = inst["frame"]["pause"]
            if inst["frame"].get("parked"):
                waits[-1]["parked"] = True
            if node.get("checks"):
                measured = {c.get("id"): c for c in inst["frame"].get("checks") or []}
                waits[-1]["checks"] = [
                    {"id": c["id"], "describe": c.get("describe") or None, "probe": c.get("probe"),
                     **{k: (measured.get(c["id"]) or {}).get(k)
                        for k in ("verdict", "exit", "output", "measured_at")}}
                    for c in node.get("checks") or []]
        elif aw == AW_AWAIT:
            # an await on invoke-async handles (2.17.1): which are still open
            seen = inst["frame"].get("seen") or []
            waits.append({"instance": iid, "node": node.id, "kind": "await",
                          "handles": list(node.get("of") or []),
                          "settle": node.get("settle"), "seconds": node.get("seconds"),
                          "due": inst["frame"].get("due"),
                          "pending": [h for h in node.get("of") or [] if h not in seen]})
        elif aw == AW_CALL and node.type == ir.T_INVOKE:
            cid = inst["frame"].get("call")
            rec = (s.get("calls") or {}).get(cid) or {}
            waits.append({"instance": iid, "node": node.id, "kind": "invoke",
                          "call": cid, "procedure": node.get("procedure"),
                          "handle": node.get("async"),
                          "fork": (rec.get("fork") or {}).get("status"),
                          "scope": (rec.get("nested") or {}).get("scope")})
        elif aw == AW_RESOURCE:
            # a mutex in the queue (docs 2.17.2): the key, who holds it, and
            # this block's place in arrival order
            key = inst["frame"].get("key")
            stand = res_mod.standing(key, res_mod.owner_id(r.store.cwd, r.store.scope, iid))
            waits.append({"instance": iid, "node": node.id, "kind": "resource",
                          "key": key, "holder": stand.get("holder"),
                          "position": stand.get("position"),
                          "granted": stand.get("result") == res_mod.GRANTED,
                          "deadline": _iso(inst["frame"]["deadline"])
                          if inst["frame"].get("deadline") is not None else None})
        elif aw == AW_PAUSE:
            waits.append({"instance": iid, "node": node.id, "kind": "pause",
                          "resume_at": inst["frame"].get("resume_at")})
        elif aw == AW_APPROVAL:
            rec = (s.get("asks") or {}).get(inst["frame"].get("ask") or "")
            if rec:
                asks.append(_describe_ask(r, iid, node, rec, env))
        elif aw == AW_LIMIT and inst["frame"].get("visit_limit"):
            key = node_key(node)
            entry = {"instance": iid, "node": node.id, "label": shown_label(r.chart, node),
                     "visits": _visits_counted(r, iid, key),
                     "max": _max_visits(r, key),
                     **_visit_scope_view(r, iid, key),
                     **_opened_at(r, iid, HOLD_VISIT)}
            hold = _visit_hold_of(r, iid)
            if hold:
                entry["visit_hold"] = _visit_hold_view(hold, entry.get("opened_at"))
                if inst["frame"].get("release_at") is not None:
                    entry["visit_hold"]["deadline"] = float(inst["frame"]["release_at"])
            visit_limits.append(entry)
        elif aw == AW_LIMIT:
            limit = {"instance": iid, "node": node.id, "label": shown_label(r.chart, node),
                     "iterations": _loop_count(inst["frame"]),
                     "max": _loop_cap(r, iid),
                     **_opened_at(r, iid, HOLD_LOOP)}
            gate = node.get("self_answer") or None
            if gate:
                # the driver's own answer to this hold (claunch-9poqc): a
                # check it may run, not a decision it may make
                limit["self_answer"] = {"describe": gate.get("describe") or "",
                                        "tool": "flow_extend"}
            hold = _limit_hold_of_node(node)
            if hold:
                limit["limit_hold"] = _visit_hold_view(hold, limit.get("opened_at"))
                if inst["frame"].get("release_at") is not None:
                    limit["limit_hold"]["deadline"] = float(inst["frame"]["release_at"])
                else:
                    # no timer runs on this hold (a card opened before the
                    # loop declared limit_hold): no deadline to show
                    limit["limit_hold"].pop("deadline", None)
            limits.append(limit)
        if node.type == ir.T_GROUP:
            frame = inst["frame"]
            groups.append({
                "instance": iid, "node": node.id, "name": node.get("name"),
                "limit": node.get("limit"), "members": len(frame.get("members") or []),
                "can_fork": frame.get("phase") == "do" and not _group_full(frame, node)
                and _group_allows(r, iid, node),
            })
            if _group_counts_live(node):
                # claunch-z6uif: the limit counts these; finished ones are tallied
                groups[-1]["limit_counts"] = ir.LIMIT_COUNTS_LIVE
                groups[-1]["live"] = group_counted(frame, node)
                groups[-1]["finished"] = int((frame.get("tally") or {}).get("count") or 0) \
                    + len(frame.get("members") or []) - groups[-1]["live"]
            if r.chart.node(node.get("member")).executor:
                groups[-1]["member_executor"] = list(r.chart.node(node.get("member")).executor)
    dels = []
    for did, rec in (s.get("delegations") or {}).items():
        entry = {k: rec.get(k) for k in ("id", "node", "label", "executor", "status",
                                         "receipt", "started", "finished")}
        for k in ("nested", "assignee", "child"):
            if rec.get(k):
                entry[k] = rec[k]
        if rec.get("held"):
            entry["held"] = True
        if rec["status"] in OPEN_DELEGATION:
            entry["brief"] = brief(r, did)
            if rec.get("errors"):
                entry["errors"] = rec["errors"][-1]
        dels.append(entry)
    calls = []
    for cid, rec in (s.get("calls") or {}).items():
        entry = {k: rec.get(k) for k in ("id", "instance", "node", "label", "procedure",
                                         "status", "started", "finished")}
        entry["scope"] = rec["nested"]["scope"]
        entry["mode"] = rec.get("mode") or CALL_MODE_INLINE
        for k in ("pack", "fork", "fallback", "by", "handle", "preempt", "masked_fail",
                  "queue_max"):
            if rec.get(k) is not None and rec.get(k) is not False:
                entry[k] = rec[k]
        if rec.get("handle"):
            entry["async"] = True
            entry["awaited_by"] = _awaited_by(r, rec)
        if rec.get("status") != CALL_OPEN:
            entry["outcome"] = rec.get("outcome")
        calls.append(entry)
    refusals = [dict(rec) for rec in (s.get("invoke_refusals") or {}).values()]
    if refusals:
        out["invoke_refusals"] = refusals
    out.update({
        "active": sorted(iid for iid, inst in r.inst.items() if inst.get("await")),
        "tasks": tasks, "choices": choices, "waits": waits,
    })
    if calls:
        out["calls"] = calls
    if groups:
        out["groups"] = groups
    if dels:
        out["delegations"] = dels
    if limits:
        out["loop_limits"] = limits
    if visit_limits:
        out["visit_limits"] = visit_limits
    if verifying:
        out["verifying"] = verifying
    if windows:
        out["waiting_window"] = windows
    if asks:
        out["asks"] = asks
    handed = handed_answers(s)
    if handed:
        out["handed_answers"] = handed
    if driver_parent_of(s):
        out["driver_parent"] = driver_parent_of(s)
    out["data"] = s.get("data")
    # Completed nodes' {outcome, value}, keyed by node label/id. The driver
    # reads its own status to decide what to do next, and a value can carry
    # the difference between a decision actually taken and one the run took
    # alone — an ask answered has the responder's handle in value.by, an ask
    # passed unanswered has "unanswered" (claunch-n74fs.1: a 0-answer pass
    # must be readable without spelunking the journal file).
    out["result"] = s.get("result") or {}
    if s.get(PERSON_PICKS):
        # the reason a person typed with a pick is their instruction to the
        # driver; the journal alone never reaches it (claunch-e437w)
        out[PERSON_PICKS] = s[PERSON_PICKS]
    move_req = s.get(MOVE_REQUEST)
    if isinstance(move_req, dict):
        if move_req.get("kind", MOVE_KIND_MOVE) == MOVE_KIND_MOVE and not move_req.get("decision") \
                and r.status in LIVE_STATUSES:
            # measured now, not when filed: the card shows what a grant does
            move_req = {**move_req, "plan": move_plan(r, str(move_req.get("node") or ""))}
        gate_view = _gate_view(s, GATE_MOVE, str(move_req.get("id") or ""))
        if gate_view:
            move_req = {**move_req, "gate": gate_view}
        out["move_request"] = move_req
    hints = []
    if tasks:
        hints.append("do each task, then flow_report(node=<instance>, outcome, value)")
    if any(ir.CHOOSER_AGENT in set(c.get("choosers") or [c.get("chooser")]) for c in choices):
        hints.append("pick with flow_select(node, option, reason)")
    users = [c.get("instance") for c in choices
             if ir.CHOOSER_USER in set(c.get("choosers") or [c.get("chooser")])]
    if users:
        parent = driver_parent_of(s)
        hints.append(f"{', '.join(map(str, users))}: the user's choice (chooser: user) -- "
                     + (f"brief them and your parent {parent} (flow_gates answers it from "
                        f"there), then stop your turn. " if parent else "brief them and stop "
                        f"your turn. ")
                     + NUDGE_HINT)
    if any(d.get("status") == "pending" for d in dels):
        hints.append("run each pending delegation's brief in a sub-agent, then "
                     "flow_delegate(delegation, outcome, value)")
    if any(d.get("status") in ("queued", "running") and d.get("executor") in executors.DISPATCHED
           for d in dels):
        hints.append("session delegations are run by a child session the daemon spawns "
                     "and come back on their own; call flow_status again later")
    if waits:
        hints.append("waits fire on their own; call flow_status again later")
    if limits:
        hints.append(f"a loop hit its max: the user decides with 'claunch cflow2 extend'. "
                     f"{NUDGE_HINT}")
    if visit_limits:
        hints.append(f"a node passed the run's max_visits: the user decides with "
                     f"'claunch cflow2 extend --visits'. {NUDGE_HINT}")
    if verifying:
        hints.append("verify commands are running; call flow_status again later")
    if windows:
        hints.append("a choice is held until its window opens (waiting_window): end your turn, "
                     "the daemon applies it then and wakes you; choosing the same option again "
                     "updates its reason, another option cancels the hold")
    if any((t.get("restart") or {}).get("status") in (RESTART_PENDING, RESTART_RUNNING)
           for t in tasks):
        hints.append("the daemon runs a task's restart command (never run it yourself); its "
                     "report is accepted once the restart result is in")
    if acc and acc.get("status") == "failed":
        hints.append("the run reached its end but acceptance checks failed: fix what they "
                     "found (flow_status checks again), or a person accepts it anyway with "
                     "'claunch cflow2 approve acceptance'")
    elif acc and acc.get("status") == "checking":
        hints.append("the run reached its end; its acceptance checks are running")
    if halts:
        hints.insert(0, f"HALTED by monitor {', '.join(halts)}: nothing moves until a person "
                        f"resumes the run ('claunch cflow2 resume'); tell the user. {NUDGE_HINT}")
    for a in asks:
        hints.append(f"{a['instance']}: {a['how']}")
    if isinstance(move_req, dict) and not move_req.get("decision") \
            and move_req.get("kind") == MOVE_KIND_REPORT:
        hints.insert(0, f"REPORT REQUESTED for {move_req.get('label') or move_req.get('node')!r} "
                        f"as {move_req.get('outcome')!r} ({move_req.get('id')}): nothing "
                        f"advances by your hand until a person answers (run page "
                        f"Report/Refuse, 'claunch cflow2 move --approve|--deny'); stop your "
                        f"turn, or withdraw it with flow_request_move(cancel=true). "
                        f"{NUDGE_HINT}")
    elif isinstance(move_req, dict) and not move_req.get("decision"):
        hints.insert(0, f"MOVE REQUESTED to {move_req.get('node')!r} ({move_req.get('id')}): "
                        f"nothing advances by your hand until a person answers (run page "
                        f"Move/Refuse, 'claunch cflow2 move --approve|--deny'); stop your turn, "
                        f"or withdraw it with flow_request_move(cancel=true). {NUDGE_HINT}")
    elif isinstance(move_req, dict) and move_req.get("decision") == "denied":
        what = ("report request for" if move_req.get("kind") == MOVE_KIND_REPORT
                else "move request to")
        hints.insert(0, f"your {what} {move_req.get('label') or move_req.get('node')!r} was "
                        f"REFUSED by "
                        f"{move_req.get('decided_by')}"
                        + (f" ({move_req.get('decided_reason')})"
                           if move_req.get("decided_reason") else "")
                        + "; continue on the declared route and say so in your next report")
    out["next"] = "; ".join(hints) or None
    return out


def journal(*, cwd: Optional[str] = None, scope: Optional[str] = None,
            limit: Optional[int] = None) -> List[Dict[str, Any]]:
    return RunStore(cwd, scope).journal(limit)


# ---------------------------------------------------------------------------
# capability resolution for a driver


def load_definition(ref: str, cwd: Optional[str] = None) -> ir.Chart:
    """Compile ``ref``: a bare name loads from the layers; a path is
    accepted only when its real path lies inside ``<cwd>/.cflow2/generated/``
    (a generated procedure). Any other path is refused."""
    from . import layers

    ref = str(ref or "").strip()
    if layers.is_name(ref):
        return layers.load(ref, cwd)
    base = store_mod.resolve_cwd(cwd)
    home = os.path.realpath(str(base / store_mod.BASE_DIR / "generated"))
    path = Path(os.path.expanduser(ref))
    if not path.is_absolute():
        path = base / path
    real = os.path.realpath(str(path))
    if os.path.commonpath([home, real]) != home or real == home:
        raise FlowError(f"{ref!r} is a path outside {home}; a v2 definition is loaded "
                        f"by name, or by path only from .cflow2/generated/")
    if not os.path.isfile(real):
        raise FlowError(f"generated definition not found: {ref}")
    return layers.load_file(real, cwd)


def resolve_caps(profile: Optional[str] = None, harness: Optional[str] = None) -> Any:
    """The capability map for a profile (or the ambient one), or ``None``.

    The ambient profile is the one whose directory is ``$CLAUDE_CONFIG_DIR``
    (a managed Claude session); the harness defaults to the profile's.
    """
    if caps_mod is None:
        return None
    from .. import config

    if not profile:
        cfg = request_context.getenv("CLAUDE_CONFIG_DIR")
        if cfg:
            try:
                p = Path(cfg).resolve()
                if p.parent == config.profiles_dir().resolve():
                    profile = p.name
            except OSError:
                profile = None
    if profile and not harness:
        try:
            from .. import lineage, profile as profile_mod
            harness = lineage.effective_harness(profile_mod.resolve_selector(profile))
        except Exception:  # noqa: BLE001 - a profile we cannot read: claude defaults
            harness = None
    try:
        return caps_mod.resolve(harness or "claude", profile=profile.split(":", 1)[0]
                                if profile else None)
    except Exception:  # noqa: BLE001 - capability layering must not block a run
        return None


# ---------------------------------------------------------------------------
# ask: approval to enter a task / a delegated decision (docs/cflow-v2.md 2.2)
#
# Entering a task with ``ask`` opens an ask record (``state["asks"][id]``,
# ids ``ask2-<hex>``) and parks the instance (``await: approval``); the driver
# cannot report on it. The record's ``resolution`` says who decides now:
#
#   routing -> the next ``from`` group has to be resolved against the mesh
#              (:mod:`.asks` does that outside the lock and applies it with
#              :func:`ask_apply_route`)
#   asked   -> responder sessions were asked; they answer with flow_answer
#              (:func:`answer`); past ``deadline`` the next group is tried
#   human   -> every group ran out under ``otherwise: human``: a person
#              answers (``claunch cflow2 approve``, the web UI)
#   self    -> every group ran out under bare ``otherwise: self``: the driver
#              decides with flow_approve
#
# A person's answer (:func:`approve` with caller user) lands whatever the
# resolution, like v1. Every new visit of the task asks again.


def _ask_spec(node: ir.Node) -> Dict[str, Any]:
    """The task's ``ask`` with every key present (charts compiled before the
    frontend normalised it stored the mapping as written)."""
    raw = dict(node.get("ask") or {})
    cands = []
    for c in raw.get("from") or []:
        c = dict(c or {})
        cands.append({"role": str(c.get("role") or "").lower(),
                      "scope": str(c.get("scope") or "any").lower(),
                      "connect": bool(c.get("connect")),
                      "owner": bool(c.get("owner"))})
    otherwise = str(raw.get("otherwise") or ASK_OTHERWISE_HUMAN)
    base, _, default = otherwise.partition(":")
    options = raw.get("options")
    if isinstance(options, dict):  # an un-normalised chart
        options = [{"name": k, "outcome": (v or {}).get("outcome", k) if isinstance(v, dict) else k,
                    "description": (v or {}).get("description", "") if isinstance(v, dict)
                    else str(v or ""),
                    **({"by": ir.OPTION_BY_USER}
                       if isinstance(v, dict) and v.get("by") == ir.OPTION_BY_USER else {})}
                   for k, v in options.items()]
    return {
        "prompt": str(raw.get("prompt") or ""),
        "brief": raw.get("brief"), "format": raw.get("format"),
        "choices": raw.get("choices"), "from_param": raw.get("from_param"),
        "delegate": _ask_delegate(raw.get("delegate")),
        "delegate_param": raw.get("delegate_param"),
        "require_reason": raw.get("require_reason") or False,
        "from": cands,
        "otherwise": base or ASK_OTHERWISE_HUMAN,
        "default_option": raw.get("default_option") or (default or None),
        "timeout": float(raw["timeout"]) if raw.get("timeout") else None,
        "timeout_param": raw.get("timeout_param"),
        # What happens as a routed responder's deadline nears (claunch-yfgz4):
        # charts compiled before these keys existed carry neither, and an ask
        # that declares neither behaves exactly as before.
        "remind_before": float(raw["remind_before"]) if raw.get("remind_before") else None,
        "extend": _ask_extend_spec(raw.get("extend")),
        # The thread its routed responders are invited into (claunch-kvh4l);
        # charts compiled before the key carry none.
        "invite": raw.get("invite") if isinstance(raw.get("invite"), str) else None,
        # How long the notice waits while a routed responder holds the
        # question (claunch-az237.9); charts compiled before the key carry none.
        "notify_after": float(raw["notify_after"]) if raw.get("notify_after") else None,
        "on_decline": raw.get("on_decline") or ASK_DECLINED,
        "on_unroutable": raw.get("on_unroutable") or None,
        "urgent": raw.get("urgent") is True,
        # What the step says about its own notice besides ``urgent``: keywords
        # the dashboard reads, never a rank (frontend.ASK_CRITERIA). Charts
        # compiled before this key was normalised simply carry none. A brief
        # ask may name them through ``${params.<p>}`` instead, resolved in
        # ``_brief_ask`` when the ask opens.
        "criteria": [str(c) for c in (raw.get("criteria") or [])
                     if isinstance(c, str)],
        "criteria_param": raw.get("criteria_param"),
        "options": list(options) if options else None,
    }


def _ask_extend_spec(raw: Any) -> Optional[Dict[str, Any]]:
    """``ask.extend`` as stored by the frontend, or ``None``."""
    if not isinstance(raw, dict) or not raw.get("max") or not raw.get("seconds"):
        return None
    return {"max": int(raw["max"]), "seconds": float(raw["seconds"])}


def _ask_criteria_value(raw: Any, errors: List[str]) -> List[str]:
    """``ask.criteria`` given as a value at open time (a ``${params.<p>}``
    reference on a brief ask), checked against the same vocabulary the
    frontend validates literals with (``frontend.ASK_CRITERIA``, imported here
    because the frontend already builds on this module's neighbours and the
    words are one list, not two).

    Wrong shapes are reported through ``errors`` -- the caller finishes the
    ask task the same way it does for a bad brief -- rather than silently
    dropping the words, which is what the brief path did before the key was
    carried at all (claunch-vdjds)."""
    from .frontend import ASK_CRITERIA

    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(v, str) for v in raw):
        errors.append(f"criteria must be a list of names, got {raw!r}")
        return []
    for one in raw:
        if one not in ASK_CRITERIA:
            errors.append(f"criteria names {one!r}; the criteria are "
                          + ", ".join(ASK_CRITERIA))
            return []
    return list(dict.fromkeys(raw))


def _ask_delegate(raw: Any) -> Optional[Dict[str, Any]]:
    """``ask.delegate`` normalised: ``{allow: [option, ...]}`` or ``None``.

    ``allow`` names the options a delegated answerer -- the driver's parent
    session -- may take. Every option stays visible to it (user decision,
    thread th-ea5c7c: the parent picks within known bounds, so its answer is
    a judgement rather than a guess), and taking one outside the list is
    recorded as a refusal and drops the question to a person
    (:func:`answer`). A person is never restricted."""
    if not isinstance(raw, dict):
        return None
    allow = raw.get("allow")
    if not isinstance(allow, list):
        return None
    names = [str(a).strip() for a in allow if str(a).strip()]
    return {"allow": names} if names else None


def _person_only_option(rec: Dict[str, Any], choice: str) -> bool:
    """Whether ``choice`` names an option only a person may take
    (``by: user``, claunch-fnu6g E).

    The engine refuses it to every answerer that is not a person -- a routed
    responder (:func:`answer`), the driver on an ``otherwise: self`` fallback,
    or the driving session's parent (:func:`approve`) -- and records the
    refusal like any other: a journal event plus the answer counted as that
    answerer's abstention, so the question keeps moving toward a person
    instead of being applied."""
    for opt in _ask_choices(rec):
        if str(opt.get("name") or "").casefold() == str(choice or "").casefold():
            return str(opt.get("by") or "").strip().lower() == ir.OPTION_BY_USER
    return False


def _ask_choices(rec: Dict[str, Any]) -> List[Dict[str, Any]]:
    if rec.get("brief") is not None:
        return list(rec.get("options") or []) + [{
            "name": q_mod.REFRAME, "outcome": q_mod.REFRAME,
            "description": "none of the options fits the problem -- say what they miss in "
                           "the reason; the asker frames the question again from it and "
                           "asks anew"}]
    if rec.get("options"):
        return list(rec["options"])
    return [{"name": ASK_APPROVE, "outcome": None, "description": "enter the task"},
            {"name": ASK_DECLINE, "outcome": rec.get("on_decline") or ASK_DECLINED,
             "description": f"do not enter it; the task finishes "
                            f"'{rec.get('on_decline') or ASK_DECLINED}'"}]


def _brief_ask(r: Run, iid: str, node: ir.Node, spec: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Resolve a brief ask (docs 2.10) when it opens: the brief, its question
    type, the fixed choices and a ``from`` given as a param. Returns the
    record fields, or None after finishing the task ``fail`` (the reasons are
    in the value and the journal's ``ask_brief_invalid``) -- or after sending
    the frame task back once when the brief's options do not match the fixed
    choices (:func:`_ask_reframe`)."""
    env = r.env(iid)
    params = env.get("params") or {}
    errors: List[str] = []

    def param(v: Any) -> Any:
        if isinstance(v, str) and v.startswith("$params."):
            return params.get(v[len("$params."):])
        return v

    decl, fmt = question_type(str(spec.get("format") or ""),
                              (r.chart.meta or {}).get("question_types") or {}, params)
    brief: Any = None
    try:
        brief = expr_mod.evaluate(spec["brief"], env)
    except expr_mod.ExprError as exc:
        errors.append(f"brief {spec['brief']}: {exc}")
    if decl is None:
        errors.append(f"no question type {fmt or spec.get('format')!r}")
    elif brief is None and not errors:
        errors.append(f"brief {spec['brief']} is empty -- the task that frames the question "
                      f"has not reported it")
    norm: Dict[str, Any] = {}
    if decl is not None and brief is not None:
        norm, errs = q_mod.validate(brief, decl)
        errors.extend(errs)
    choices = param(spec.get("choices"))
    mismatch: Optional[str] = None
    if choices is not None and not errors:
        if not isinstance(choices, list) or not all(isinstance(c, str) for c in choices):
            errors.append(f"choices must be a list of option names, got {choices!r}")
        else:
            got = sorted(n.lower() for n in q_mod.option_names(norm, decl))
            want = sorted(c.lower() for c in choices)
            if got != want:
                mismatch = (f"the brief's options ({', '.join(q_mod.option_names(norm, decl))}) "
                            f"must be exactly the fixed choices ({', '.join(choices)})")
                errors.append(mismatch)
            else:
                # the definition branches on these names (cases): the answer
                # must come back spelled as the definition wrote them
                norm = _respell_choices(norm, decl, choices)
    cands = spec["from"]
    if spec.get("from_param") and not errors:
        raw_from = param(spec["from_param"])
        if raw_from:
            from ..cflow import model as v1

            try:
                d = v1._parse_delegate({"from": raw_from}, f"task {node.label}: ask")
                cands = [{"role": c.role, "scope": c.scope, "connect": c.connect,
                          "owner": c.owner}
                         for c in d.candidates]
            except v1.WorkflowError as exc:
                errors.append(f"from: {exc}")
        else:
            cands = []
    dg = spec.get("delegate")
    if spec.get("delegate_param") and not errors:
        dg = _ask_delegate(param(spec["delegate_param"]))
    timeout_v = spec.get("timeout")
    if spec.get("timeout_param") and not errors:
        # A shared procedure passes its caller's deadline through, so the
        # definition that opens the question decides how long a candidate
        # group holds it before the next one (or a person) gets it.
        raw_t = param(spec["timeout_param"])
        timeout_v = None
        if raw_t not in (None, "", 0):
            try:
                timeout_v = float(raw_t)
            except (TypeError, ValueError):
                errors.append(f"timeout: {raw_t!r} is not a number of seconds")
            else:
                if timeout_v <= 0:
                    errors.append(f"timeout: must be greater than 0, got {raw_t!r}")
    crit: List[str] = list(spec.get("criteria") or [])
    if spec.get("criteria_param") and not errors:
        # A shared procedure passes its caller's words through a param, so the
        # definition that opens the question owns them. The words are checked
        # here against the same vocabulary the frontend uses, because a list
        # given this way cannot be checked before the value exists
        # (claunch-vdjds).
        raw_c = param(spec["criteria_param"])
        crit = _ask_criteria_value(raw_c, errors)
    if dg and decl is not None and brief is not None and not errors:
        # The allow list names options of *this* brief, which only exists now:
        # a shared procedure passes its caller's list through a param, so a
        # name that the brief never offers is caught here.
        offered = {str(o.get("name") or "").casefold()
                   for o in (norm.get(decl["options"]) or [])}
        missing = [a for a in dg["allow"] if a.casefold() not in offered]
        if missing:
            errors.append(f"delegate.allow names {', '.join(missing)}, which the brief's "
                          f"options ({', '.join(sorted(offered))}) do not have")
    if errors:
        # A brief whose options do not match the fixed choices is a framing
        # slip the frame task can repair: it is asked again once, with the
        # engine's own error in its prompt (claunch-q4cqy.3). Every other
        # error finishes the task as before.
        if mismatch is not None and _ask_reframe(r, iid, node, mismatch):
            return None
        r.emit("ask_brief_invalid", node=node.id, instance=iid, format=fmt, errors=errors)
        _complete(r, iid, ir.OUTCOME_FAIL,
                  {"reason": "the question brief is not usable: " + "; ".join(errors),
                   "errors": errors})
        return None
    return {"format": fmt, "brief": norm, "options": q_mod.ask_options(norm, decl),
            "from": cands, "question_text": q_mod.render_text(norm, decl),
            "delegate": dg, "timeout": timeout_v, "criteria": crit,
            "require_reason": bool(param(spec.get("require_reason")))}


def _respell_choices(brief: Dict[str, Any], decl: Dict[str, Any],
                     choices: List[str]) -> Dict[str, Any]:
    """The brief with its option names (and its recommendation) in the fixed
    choices' spelling; they already match without case."""
    spell = {c.casefold(): c for c in choices}
    out = json.loads(json.dumps(brief))
    for item in out.get(decl["options"]) or []:
        name = item.get("name")
        if isinstance(name, str) and name.casefold() in spell:
            item["name"] = spell[name.casefold()]
    rec = decl.get("recommendation")
    if rec and isinstance(out.get(rec), str) and out[rec].casefold() in spell:
        out[rec] = spell[out[rec].casefold()]
    return out


#: How many times one ask may send its frame task back before the mismatch
#: finishes the run (claunch-q4cqy.3). The engine's own state, not a workflow
#: key: the fix must not change what a definition may declare.
ASK_REFRAME_LIMIT = 1


def _ask_reframe(r: Run, iid: str, node: ir.Node, error: str) -> bool:
    """Re-run the task that framed this ask, once, with ``error`` in its
    prompt. Returns False (the caller finishes the ask task ``fail``) when
    there is no frame task to go back to or the budget is spent.

    The ask task itself is usually a plain task in a ``waterfall``
    (``[ask-frame, ask-pose]`` in ask-common's ask-user): its parent is that
    seq, the child just before it is the task whose report carried the brief,
    and the seq's ``idx`` says which child is running. Rewinding that index
    by one makes the seq enter the frame task again; when it reports, the seq
    advances back to this ask with the new brief. The count is kept on the
    seq instance, so it is per visit -- a loop that asks again later starts
    with a fresh budget -- and the ask instance that never opened is dropped.
    """
    inst = r.inst.get(iid)
    if inst is None:
        return False
    parent = inst.get("parent")
    if not parent or parent not in r.inst:
        return False
    pinst = r.inst[parent]
    pnode = r.chart.node(pinst["node"])
    if pnode.type != ir.T_SEQ:
        return False
    frame = pinst["frame"]
    idx = int(frame.get("idx") or 0)
    children = pnode.get("children") or []
    if idx <= 0 or idx > len(children):
        return False
    prev_node = r.chart.node(children[idx - 1])
    if prev_node.type != ir.T_TASK:
        return False
    used = int((frame.get("ask_reframe") or {}).get(str(idx)) or 0)
    if used >= ASK_REFRAME_LIMIT:
        return False
    prev_value = ((r.state.get("result") or {}).get(node_key(prev_node)) or {}).get("value")
    _forget(r, iid)
    frame["idx"] = idx - 1
    frame.setdefault("ask_reframe", {})[str(idx)] = used + 1
    r.emit("ask_reframe", node=node.id, instance=iid, reframe=prev_node.id,
           attempt=used + 1, limit=ASK_REFRAME_LIMIT, error=error)
    new_iid = _enter_child(r, parent, children[idx - 1], "seq",
                           {"prev": prev_value if prev_value is not None else {}})
    if new_iid and new_iid in r.inst:
        r.inst[new_iid]["frame"]["ask_retry"] = {"error": error, "attempt": used + 1,
                                                 "limit": ASK_REFRAME_LIMIT}
    return True




def rule_active(rule: Dict[str, Any], env: Dict[str, Any]) -> bool:
    """Whether a rule applies under ``env`` (docs 2.5 ``when``). A rule
    without ``when`` always applies; one whose expression cannot be
    evaluated applies too (a rule fails toward being shown)."""
    cond = (rule or {}).get("when")
    if cond is None:
        return True
    try:
        return expr_mod.truthy(expr_mod.evaluate(cond, env))
    except (expr_mod.ExprError, TypeError, ValueError, RecursionError, OverflowError):
        return True


def _rule_ids(node: ir.Node, src: Optional[Dict[str, Any]]) -> List[str]:
    """The rule ids a task's prompt was rendered from (claunch-kivuk).

    A definition replacement can add a rule to, or remove one from, a node
    that is already under way. The *text* of a rule was frozen first
    (claunch-f1og0), but the *list* is what decides which bodies get appended
    to the prompt, so it has to come from the same place the text does: when
    ``src`` carries the ids it entered under, those are the ids -- otherwise
    the prompt would keep an old rule body while the row beside it listed a
    rule the prompt never carried, or the other way round. ``when`` stays
    live (claunch-cetzf.1) because the body carries it and it is re-evaluated
    on every read.

    Without ``src`` (a task not yet entered, or a state written before
    ``prompt_src`` existed) the live chart is the only copy and is used."""
    frozen = (src or {}).get("rules")
    if isinstance(frozen, list):
        return [str(rid) for rid in frozen]
    return list(node.get("rules") or [])


def rules_view(r: Run, node: ir.Node, env: Dict[str, Any],
               src: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """The node's rules for a status payload: id, text and, for a
    conditional rule, its ``when`` and whether it holds now.

    ``src`` is the definition text the instance entered under
    (:func:`_prompt_src`). The rules a task row shows must be the ones its
    prompt was rendered from -- the ids (:func:`_rule_ids`) and the bodies
    (:func:`_src_rules`) both come from ``src``, so a rule added or removed
    by a replacement does not appear beside a prompt that lacks it
    (claunch-f1og0, claunch-kivuk). ``when`` is still evaluated against
    ``env`` now, which is the half that stays live (claunch-cetzf.1)."""
    bodies = _src_rules(src) if src is not None else None
    out = []
    for rid in _rule_ids(node, src):
        body = (bodies or {}).get(rid) or (r.chart.rules or {}).get(rid) or {}
        entry: Dict[str, Any] = {"id": rid, "text": body.get("text")}
        if body.get("when") is not None:
            entry["when"] = body["when"]
            entry["active"] = rule_active(body, env)
        out.append(entry)
    return out


def node_prompt(r: Run, node: ir.Node, env: Dict[str, Any],
                src: Optional[Dict[str, Any]] = None) -> str:
    """The task's rendered prompt with the conditional rules that hold under
    ``env`` appended under the rules header. Unconditional rules were baked
    in at compile time (frontend); conditional ones are decided here, on
    every read, so a changed input shows up in the next status, brief and
    reminder (claunch-cetzf.1).

    ``src`` is the definition text this instance entered under
    (:func:`_prompt_src`): a live run's definition can be replaced, and a task
    already under way must keep reading the prompt it was started with
    (claunch-f1og0). That covers the rule *bodies* too -- a rule's text is
    appended to this prompt (docs 2.5), so a reworded rule would reword a
    running task's prompt if it were read from the live chart. What stays
    live is ``env``: the ``when`` of a conditional rule is evaluated on every
    read, and the prompt template is rendered on every read, so a changed
    input still shows up (claunch-cetzf.1). Without ``src`` (a call site that
    has no instance, or a state written before this key existed) the chart's
    current text is used."""
    if src is None:
        return _render_prompt(r, node.get("prompt"), list(node.get("rules") or []),
                              env, r.chart)
    return _render_prompt(r, src.get("prompt"), _rule_ids(node, src),
                          env, r.chart, _src_rules(src))


def _render_prompt(r: Run, prompt: Any, rule_ids: List[str],
                   env: Dict[str, Any], chart: ir.Chart,
                   bodies: Optional[Dict[str, Dict[str, Any]]] = None) -> str:
    text = render(prompt, env)
    extra = []
    for rid in rule_ids:
        body = (bodies or {}).get(rid) or (chart.rules or {}).get(rid) or {}
        if body.get("when") is not None and rule_active(body, env):
            extra.append(str(body.get("text") or "").strip())
    extra = [t for t in extra if t]
    if not extra:
        return text
    if RULES_HEADER in text:
        return text.rstrip("\n") + "\n" + "\n".join(extra) + "\n"
    return (text.rstrip("\n") + ("\n\n" if text.strip() else "") + RULES_HEADER + "\n"
            + "\n".join(extra) + "\n")


def _prompt_src(node: ir.Node, chart: ir.Chart) -> Dict[str, Any]:
    """The definition text an instance is entered under, stored on the instance.

    A run's chart can be replaced while it is live (:func:`update_definition`),
    and the task already under way keeps the prompt it was started with
    (claunch-f1og0) -- the user's own constraint was that prompt changes need
    not be carried back. Freezing the *definition text* rather than the
    rendered string keeps the other rule intact: ``env`` is rendered on every
    read, so an input written during the task still shows up
    (claunch-cetzf.1).

    The rules are frozen as bodies (``id``, ``text``, ``when``), not as ids
    alone: a rule's text is appended to the prompt (docs 2.5), so freezing the
    id alone would leave the text to be read from the live chart and a reworded
    rule would still reword a running task. ``when`` is frozen with it and
    evaluated against ``env`` on every read -- that is where liveness lives.
    A rule id the chart does not define is kept with an empty body so a
    reference does not silently disappear.

    The id *list* is frozen too (``rules``), and that is a separate half
    (claunch-kivuk): a replacement can add a rule to the node or take one
    away, and a row that listed the live ids beside a prompt rendered from
    the frozen ones would describe a prompt the task never received.
    :func:`_rule_ids` reads this list for both the prompt and the row."""
    rules = []
    for rid in node.get("rules") or []:
        body = (chart.rules or {}).get(rid) or {}
        rules.append({"id": rid, "text": body.get("text"), "when": body.get("when")})
    return {"prompt": node.get("prompt"), "rules": [r["id"] for r in rules],
            "rule_bodies": rules}


def _src_rules(src: Optional[Dict[str, Any]]) -> Optional[Dict[str, Dict[str, Any]]]:
    """The frozen rule bodies of ``src`` keyed by id, or ``None`` when the
    source predates them (then the live chart's rules are the only copy)."""
    frozen = (src or {}).get("rule_bodies")
    if not isinstance(frozen, list):
        return None
    return {str(b.get("id")): b for b in frozen if isinstance(b, dict)}



def _task_prompt(r: Run, iid: str, node: ir.Node, env: Dict[str, Any]) -> str:
    """The task's rendered prompt (:func:`node_prompt`), plus the engine's
    note when this visit is a re-ask (:func:`_ask_note`)."""
    text = node_prompt(r, node, env, _src_of(r, iid))
    retry = (r.inst.get(iid) or {}).get("frame", {}).get("ask_retry")
    return text + "\n\n" + _retry_note(retry) if retry else text


def _src_of(r: Run, iid: str) -> Optional[Dict[str, Any]]:
    """The definition text instance ``iid`` entered under, or ``None`` for a
    state written before ``prompt_src`` existed."""
    src = (r.inst.get(iid) or {}).get("prompt_src")
    return src if isinstance(src, dict) else None


def _subtree_srcs(r: Run, root_iid: Optional[str]) -> Dict[str, Dict[str, Any]]:
    """The frozen definition text of the delegated subtree's instances that
    have already entered, keyed by node id (claunch-kivuk).

    :func:`brief` renders a delegate's task prompts, and a definition replaced
    while the delegation is open must not reword a task that already entered
    -- the rule the task row (:func:`_task_prompt`), the ask row
    (:func:`_describe_ask`) and the choice row (:func:`_frozen_prompt`)
    already follow (claunch-f1og0). The instance that matters in practice is
    the delegation root itself: the delegating run enters it before the brief
    is handed out, so its own ``prompt_src`` is the text it was started with.
    Deeper instances are walked too -- a subtree re-entered inline after a
    failed delegation leaves them behind.

    A node with no instance is left out on purpose: a task not yet started
    reads the definition as it stands now, which is the point of replacing
    it. When one node has several instances the earliest wins; they entered
    under the same definition unless a replacement landed between them, and
    the brief cannot carry two prompts for one task."""
    out: Dict[str, Dict[str, Any]] = {}
    if not root_iid or root_iid not in r.inst:
        return out
    queue = [root_iid]
    while queue:
        iid = queue.pop(0)
        src = _src_of(r, iid)
        node_id = r.inst[iid].get("node")
        if src is not None and node_id and node_id not in out:
            out[node_id] = src
        queue.extend(r.children_of(iid))
    return out


def _frozen_prompt(r: Run, iid: str, node: ir.Node, env: Dict[str, Any]) -> str:
    """A choice row's text under the definition the instance entered with.

    The choice row never carried rules (unlike a task row), so this renders
    the prompt alone -- but from the frozen source, so a live definition
    replacement does not reword a choice a person is looking at
    (claunch-f1og0)."""
    src = _src_of(r, iid)
    return render(src.get("prompt") if src else node.get("prompt"), env)


def _retry_note(retry: Dict[str, Any]) -> str:
    return (
        f"── 엔진이 앞 보고를 되돌렸다 (재질문 {retry.get('attempt')}/{retry.get('limit')}) ──\n"
        "앞 보고의 brief가 이 ask의 고정 선택지와 맞지 않았다:\n\n"
        f"  {retry.get('error')}\n\n"
        "options의 name을 위 고정 목록과 정확히 같게 맞춰 다시 보고한다. 빠진 이름은 "
        "options에 더하고, 고정 목록에 없는 이름은 지운다. 이번에도 맞지 않으면 이 런은 "
        "실패로 끝난다.\n"
    )


def _ask_invite_thread(raw: Optional[str], env: Dict[str, Any]) -> Optional[str]:
    """``ask.invite`` rendered against the run when the ask opens: the thread
    id, or None when the reference is unresolved (the run has no such
    thread yet -- ``render`` leaves a null reference as written)."""
    if not raw:
        return None
    value = render(raw, env).strip()
    if not value or "${" in value or value in ("None", "null"):
        return None
    return value


def _open_ask(r: Run, iid: str, node: ir.Node) -> None:
    spec = _ask_spec(node)
    brief = None
    if spec.get("brief"):
        brief = _brief_ask(r, iid, node, spec)
        if brief is None:
            return
        spec["options"], spec["from"] = brief["options"], brief["from"]
        spec["delegate"] = brief.get("delegate") or spec.get("delegate")
        spec["criteria"] = brief.get("criteria") or spec.get("criteria") or []
        if brief.get("timeout") is not None:
            spec["timeout"] = brief["timeout"]
    aid = f"ask2-{secrets.token_hex(4)}"
    rec: Dict[str, Any] = {
        "id": aid, "instance": iid, "node": node.id, "label": shown_label(r.chart, node),
        "kind": "decision" if spec["options"] else "approval",
        "prompt": render(spec["prompt"], r.env(iid)),
        "from": spec["from"], "otherwise": spec["otherwise"],
        "default_option": spec["default_option"], "timeout": spec["timeout"],
        "remind_before": spec.get("remind_before"), "extend": spec.get("extend"),
        "notify_after": spec.get("notify_after"),
        "invite": _ask_invite_thread(spec.get("invite"), r.env(iid)),
        "on_decline": None if spec["options"] else spec["on_decline"],
        "on_unroutable": spec.get("on_unroutable"), "urgent": bool(spec.get("urgent")),
        "criteria": list(spec.get("criteria") or []),
        "delegate": spec.get("delegate"),
        "options": spec["options"], "status": "open",
        "resolution": RES_ROUTING if spec["from"] else None,
        "group": 0, "asked": [], "skipped": [], "deadline": None, "deferrals": 0,
        "retry_at": None, "opened": store_mod.utcnow(), "opened_at": r.now,
        "visit": int((r.state.get("visits") or {}).get(node_key(node)) or 0),
    }
    because = _ask_because(r, iid)
    if because:
        rec["because"] = because
    if brief is not None:
        rec.update(format=brief["format"], brief=brief["brief"],
                   question_text=brief["question_text"], intro=rec["prompt"],
                   require_reason=brief["require_reason"])
        if not rec["prompt"]:
            rec["prompt"] = brief["question_text"]
        else:
            rec["prompt"] = rec["prompt"].rstrip() + "\n\n" + brief["question_text"]
    r.state.setdefault("asks", {})[aid] = rec
    r.inst[iid]["await"] = AW_APPROVAL
    r.inst[iid]["frame"]["ask"] = aid
    r.state.setdefault("approvals", []).append({
        "kind": "ask", "instance": iid, "node": node.id, "label": shown_label(r.chart, node),
        "ask": aid, "resolution": rec["resolution"],
    })
    r.emit("waiting", node=node.id, instance=iid, kind="ask", ask=aid, ask_kind=rec["kind"],
           candidates=[_cand_text(c) for c in spec["from"]] or None,
           otherwise=spec["otherwise"])
    if not spec["from"]:
        _ask_fall(r, rec, "the ask declares no 'from' candidates")
    elif spec["from"] and not _ask_routable(r, spec["from"]):
        # Every candidate is the driver's parent and this run has none: the
        # question is a person's from the moment it opens, exactly as it was
        # before the definition declared the parent (claunch-rbn72). Waiting
        # for a routing pass that could only skip the group would leave the
        # ask in `routing` -- not `waiting_approval` -- so a person's card
        # never rose. `_gate_routable` makes the same call for a routed gate.
        # A parent on another host (claunch-oyrb6.2) lands here too: the
        # card says where it is and why it is not asked.
        from .. import parent_ref

        why = parent_ref.no_parent_reason(driver_parent_ref(r.state))
        rec["skipped"].append({"group": 0,
                               "candidate": f"{PARENT_ROLE} (driver's parent)",
                               "reason": why})
        _ask_fall(r, rec, why)


def _ask_routable(r: Run, cands: List[Dict[str, Any]]) -> bool:
    """Whether any of ``cands`` could answer now -- the ask counterpart of
    :func:`_gate_routable`. A ``{role: parent}`` candidate needs the run to
    have a parent; any other candidate is left to routing, which reads the
    mesh roster and knows when it cannot."""
    parent = driver_parent_of(r.state)
    for c in cands:
        if (c or {}).get("role") != PARENT_ROLE or parent:
            return True
    return False


# -- gate asks: a person's gate routed to the parent ------------------------
#
# A ``chooser: user`` choice and the driver's move/report request are gates
# only a person may pass (docs 2.11). In a parent/child hierarchy the parent
# is the one who would have been asked anyway (claunch-vjp4y); this is where
# a gate declares *which of its options* that parent may take, for how long
# it is asked, and what happens when it does not answer (claunch-vjp4y.2.1).
#
# The mechanism is the ask machinery, not a second copy of it: the gate is
# opened as an ordinary ask record (its ``gate`` field says what its answer
# applies to), so ``asks.route`` resolves the candidate groups, a
# ``{role: parent}`` candidate is typed into the parent's terminal,
# ``_expire_asks`` / ``_ask_escalate`` move the question on at the deadline,
# ``_delegated_refusal`` enforces ``delegate.allow``, and a person's answer is
# still the gate's own (``select`` / ``resolve_move``), never restricted.


def _gate_decl(r: Run, target: str) -> Optional[Dict[str, Any]]:
    """The run's ``gates:`` declaration for a move/report gate.

    A ``report`` gate without its own entry is answered by the ``move`` one:
    both are ``resolve_move`` verdicts (``approve`` / ``deny``), and a
    definition that delegates the move gate has said how the run's off-route
    requests are answered."""
    gates = (r.chart.meta or {}).get("gates") or {}
    kind = MOVE_KIND_REPORT if target == MOVE_KIND_REPORT else MOVE_KIND_MOVE
    decl = gates.get(kind)
    if decl is None and kind == MOVE_KIND_REPORT:
        decl = gates.get(MOVE_KIND_MOVE)
    return dict(decl) if isinstance(decl, dict) else None


def _gate_spec(r: Run, target: str,
               node: Optional[ir.Node] = None) -> Optional[Dict[str, Any]]:
    """The gate's delegation, normalised: ``{from, timeout, delegate}`` or
    ``None`` when the gate declares none (it is then the person's alone, as
    before)."""
    decl = (node.get("gate") if node is not None else None) if target == GATE_CHOICE \
        else _gate_decl(r, target)
    if not isinstance(decl, dict) or not decl:
        return None
    timeout = decl.get("timeout")
    return {
        "from": [{"role": str((c or {}).get("role") or "").lower(),
                  "scope": str((c or {}).get("scope") or "any").lower(),
                  "connect": bool((c or {}).get("connect")),
                  "owner": bool((c or {}).get("owner"))}
                 for c in decl.get("from") or []],
        "timeout": float(timeout) if timeout else None,
        "delegate": _ask_delegate(decl.get("delegate")),
    }


def _gate_routable(r: Run, spec: Dict[str, Any]) -> bool:
    """Whether any declared candidate could answer now. A ``{role: parent}``
    candidate needs the run to have a parent; with none, the gate would open
    an ask that falls to a person on the spot, which is the state the gate is
    in already."""
    parent = driver_parent_of(r.state)
    for c in spec.get("from") or []:
        if c.get("role") != PARENT_ROLE or parent:
            return True
    return False


def _gate_open_for(r: Run, target: str, instance: str) -> Optional[Dict[str, Any]]:
    """The open gate ask of ``instance`` for ``target``, if one is."""
    for rec in (r.state.get("asks") or {}).values():
        g = rec.get("gate") or {}
        if rec.get("status") == "open" and g.get("target") == target \
                and g.get("instance") == instance:
            return rec
    return None


def _gate_view(state: Dict[str, Any], target: str,
               instance: str) -> Optional[Dict[str, Any]]:
    """What ``status`` shows about a gate that is also with the parent: the
    ask it is, its candidate groups, who was asked, the deadline, and the
    options the parent may take. ``None`` when the gate declares nothing --
    the run then behaves exactly as it did before delegation."""
    rec = None
    for cand in (state.get("asks") or {}).values():
        g = cand.get("gate") or {}
        if g.get("target") == target and str(g.get("instance") or "") == str(instance):
            rec = cand
    if rec is None:
        return None
    return {
        "ask": rec.get("id"), "status": rec.get("status"),
        "resolution": rec.get("resolution"),
        "from": [_cand_text(c) for c in rec.get("from") or []],
        "asked": [e.get("handle") for e in rec.get("asked") or []],
        "deadline": rec.get("deadline"),
        "allow": (rec.get("delegate") or {}).get("allow"),
        **({"skipped": [s.get("reason") for s in rec.get("skipped") or []]}
           if rec.get("skipped") else {}),
    }


def _gate_prompt(asked: str, chosen: List[str], options: List[str], why: str) -> str:
    allowed = ", ".join(chosen) if chosen else "(none)"
    names = ", ".join(options)
    return (f"{asked}\n\nAs the run's parent you may take: {allowed}. "
            f"Its options are: {names}. Any other option is recorded and the question "
            f"goes on to the person -- so pick only what you would answer for them."
            + (f"\n\n{why}" if why else ""))


def _gate_open(r: Run, target: str, *, instance: str, node_id: str, label: str,
               spec: Dict[str, Any], options: List[Dict[str, Any]], prompt: str,
               require_reason: bool = False) -> Dict[str, Any]:
    """Open the gate as an ask record routed by the ask machinery."""
    aid = f"ask2-{secrets.token_hex(4)}"
    rec: Dict[str, Any] = {
        "id": aid, "instance": instance, "node": node_id, "label": label,
        "kind": "decision",
        "gate": {"id": f"g-{secrets.token_hex(3)}", "target": target,
                 "instance": instance, "node": node_id},
        "prompt": prompt, "require_reason": bool(require_reason),
        "from": spec["from"], "otherwise": ASK_OTHERWISE_HUMAN,
        "default_option": None, "timeout": spec.get("timeout"),
        "on_decline": None, "on_unroutable": None, "urgent": False, "criteria": [],
        "delegate": spec.get("delegate"),
        "options": list(options), "status": "open",
        "resolution": RES_ROUTING, "group": 0, "asked": [], "skipped": [],
        "deadline": None, "deferrals": 0, "retry_at": None,
        "opened": store_mod.utcnow(), "opened_at": r.now,
        "visit": int((r.state.get("visits") or {}).get(node_id) or 0),
    }
    r.state.setdefault("asks", {})[aid] = rec
    r.emit("gate_delegated", node=node_id, instance=instance, target=target, ask=aid,
           candidates=[_cand_text(c) for c in spec["from"]],
           timeout=spec.get("timeout"),
           allow=(spec.get("delegate") or {}).get("allow") or None)
    return rec


def _gate_open_choice(r: Run, iid: str, node: ir.Node) -> Optional[Dict[str, Any]]:
    """A person's gate stood: ask the parent too, if the choice declared
    candidates and one of them can answer now.

    Only a gate whose chooser names the parent opens one
    (claunch-rbn72.3): ``chooser: [user]`` is the person alone, and opening
    a routing record for it would hand the parent a door the definition
    closed. The scalar ``user`` names it, as it always effectively did."""
    if ir.CHOOSER_PARENT not in ir.chooser_set(node):
        return None
    spec = _gate_spec(r, GATE_CHOICE, node)
    if not spec or not spec["from"] or not _gate_routable(r, spec):
        return None
    if _gate_open_for(r, GATE_CHOICE, iid) is not None:
        return None
    options = [{"name": o["name"], "outcome": None,
                "description": o.get("description") or ""}
               for o in node.get("options") or []]
    label = shown_label(r.chart, node) or node.id
    body = (render(node.get("prompt"), r.env(iid)) or "").strip()
    asked = f"The choice {label!r} stands on a person" + (f":\n\n{body}" if body else ".")
    allow = (spec.get("delegate") or {}).get("allow") or [o["name"] for o in options]
    return _gate_open(r, GATE_CHOICE, instance=iid, node_id=node.id, label=label,
                      spec=spec, options=options,
                      prompt=_gate_prompt(asked, allow, [o["name"] for o in options], ""),
                      require_reason=bool(node.get("require_reason")))


def _gate_open_move(r: Run, request: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The driver filed a move/report request: ask the parent too, if the run
    declares ``gates.move`` (or ``gates.report``) and a candidate can answer."""
    if pending_move(r.state) is not request:
        return None
    target = GATE_MOVE
    spec = _gate_spec(r, MOVE_KIND_REPORT if request.get("kind") == MOVE_KIND_REPORT
                      else MOVE_KIND_MOVE)
    if not spec or not spec["from"] or not _gate_routable(r, spec):
        return None
    if _gate_open_for(r, target, str(request["id"])) is not None:
        return None
    label = request.get("label") or request.get("node") or ""
    what = ("report the task" if request.get("kind") == MOVE_KIND_REPORT
            else "move the run to")
    asked = (f"{request.get('by') or 'The driver'} asks you to {what} {label!r}:\n\n"
             f"{request.get('reason') or ''}".rstrip())
    options = [{"name": "approve", "outcome": None,
                "description": "grant it: the run does what the request asks"},
               {"name": "deny", "outcome": None,
                "description": "refuse it: the run stays where it stands"}]
    allow = (spec.get("delegate") or {}).get("allow") or list(MOVE_VERDICTS)
    return _gate_open(r, target, instance=str(request["id"]), node_id=str(request.get("node") or ""),
                      label=label, spec=spec, options=options,
                      prompt=_gate_prompt(asked, allow, list(MOVE_VERDICTS), ""))


def _gate_close(r: Run, *, target: Optional[str] = None, instance: Optional[str] = None,
                why: str = "", by: Optional[str] = None,
                skip: Optional[str] = None) -> List[Dict[str, Any]]:
    """The gate is answered or gone: its ask is closed with ``why``, and the
    responders still holding it are told. ``skip`` leaves one record alone
    (the answer being applied)."""
    closed = []
    for rec in (r.state.get("asks") or {}).values():
        if rec.get("status") != "open" or not rec.get("gate"):
            continue
        g = rec["gate"]
        if target is not None and g.get("target") != target:
            continue
        if instance is not None and str(g.get("instance") or "") != str(instance):
            continue
        if skip is not None and rec.get("id") == skip:
            continue
        _withdraw(r, rec, why or "the gate is answered")
        rec["status"] = "closed"
        rec["closed"] = store_mod.utcnow()
        rec["closed_why"] = why
        r.emit("ask_closed", ask=rec["id"], node=rec.get("node"),
               instance=g.get("instance"), target=g.get("target"),
               why=why or None, by=by)
        closed.append(rec)
    return closed


def _gate_apply(r: Run, rec: Dict[str, Any], choice: str, *, by: str,
                reason: Optional[str], job: Dict[str, Any]) -> None:
    """Apply a gate ask's answer as the gate's own answer.

    The pick is judged by the same rules a typed ``flow_select`` is
    (:func:`_select_check`), and the move verdict by the code path a person's
    ``resolve_move`` takes (:func:`_apply_move_verdict`) -- the answer's
    authority is the routing, the application is the gate's."""
    g = rec.get("gate") or {}
    target = g.get("target")
    if target == GATE_CHOICE:
        iid = str(g.get("instance") or "")
        inst = r.inst.get(iid) or {}
        if inst.get("await") != AW_CHOOSE:
            raise FlowError(
                f"the choice {rec.get('label') or iid!r} is no longer waiting for a pick; "
                f"nothing was applied -- refuse it instead ({ASK_ABSTAIN})")
        _iid, n, opt = _select_check(r, iid, choice, caller=CALLER_PARENT, who=by,
                                     reason=reason)
        opens = _window_opens(r, n, opt)
        if opens is not None and r.now < opens:
            raise FlowError(
                f"option {choice!r} is paced (interval); its window opens at "
                f"{_iso(opens)} -- answer again then")
        _take_option(r, iid, n, opt, reason, by, delegated=True)
        return
    if target == GATE_MOVE:
        pending = pending_move(r.state)
        if pending is None or str(pending.get("id")) != str(g.get("instance")):
            raise FlowError(
                f"the request {g.get('instance')!r} is no longer pending; nothing was "
                f"applied -- refuse it instead ({ASK_ABSTAIN})")
        _apply_move_verdict(r, pending, choice, by=by, note=(reason or "").strip(),
                            verify_runner=None, now=r.now, job=job)
        _gate_close(r, target=GATE_MOVE, instance=str(pending.get("id")),
                    why=f"answered by {by}: {choice}", by=by, skip=rec.get("id"))
        return
    raise FlowError(f"unknown gate {target!r}: nothing was applied")


def _ask_because(r: Run, iid: str) -> Optional[Dict[str, Any]]:
    """Why the run reached the ask ``iid``: the nearest enclosing choice whose
    option it sits under, with the reason its chooser gave (``None`` when no
    choice encloses it). The card and the responders' message show it, so a
    person does not have to read the journal to learn why the question
    opened (claunch-0rjnn.2: s6086's landing-review stood before a person
    with only its static prompt; the delta-0 reason was in the journal)."""
    seen = set()
    cur = (r.inst.get(iid) or {}).get("parent")
    while cur and cur in r.inst and cur not in seen:
        seen.add(cur)
        inst = r.inst[cur]
        frame = inst.get("frame") or {}
        if frame.get("option"):
            node = r.chart.nodes.get(inst.get("node"))
            label = (shown_label(r.chart, node) if node is not None else None) \
                or inst.get("node")
            return {"choice": label, "instance": cur, "option": frame["option"],
                    "reason": frame.get("option_reason") or "",
                    "by": frame.get("option_by") or ""}
        cur = inst.get("parent")
    return None


def _ask_route(rec: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The groups the question went through before it stood where it is now,
    each with who was in it and why it moved on (``skipped`` records, in
    order) -- the card's "who was asked" trail (claunch-0rjnn.1)."""
    cands = rec.get("from") or []
    out = []
    for s in rec.get("skipped") or []:
        g = s.get("group")
        group = _cand_text(cands[g]) if isinstance(g, int) and 0 <= g < len(cands) else ""
        out.append({"group": g, "candidates": group, "who": s.get("candidate") or "",
                    "reason": s.get("reason") or ""})
    return out


def _cand_text(c: Dict[str, Any]) -> str:
    if c.get("owner"):
        return "owner (the run's worktree record)"
    notes = [x for x in ("" if c.get("scope") in (None, "", "any") else c["scope"],
                         "connect" if c.get("connect") else "") if x]
    return f"{c.get('role')} ({', '.join(notes)})" if notes else str(c.get("role"))


def _ask_sync_approval(r: Run, rec: Dict[str, Any]) -> None:
    for a in r.state.get("approvals") or []:
        if a.get("kind") == "ask" and a.get("ask") == rec["id"]:
            a["resolution"] = rec.get("resolution")


def _ask_fall(r: Run, rec: Dict[str, Any], cause: str) -> None:
    """Every candidate group is spent: ``otherwise`` decides who answers."""
    _to_parent_settle(rec, cause)
    rec["asked"], rec["deadline"], rec["retry_at"] = [], None, None
    rec["group"] = len(rec.get("from") or [])
    otherwise = rec.get("otherwise") or ASK_OTHERWISE_HUMAN
    default = rec.get("default_option") if otherwise == ASK_OTHERWISE_SELF else None
    r.emit("fallback", decision="ask", ask=rec["id"], node=rec["node"],
           instance=rec["instance"], cause=cause,
           route=f"ask -> {otherwise}" + (f":{default}" if default else ""))
    rec["resolution"] = RES_SELF if otherwise == ASK_OTHERWISE_SELF else RES_HUMAN
    _ask_sync_approval(r, rec)
    if default:
        try:
            default = _ask_decision(rec, default)
        except FlowError:
            return  # a default naming no option: the driver decides
        _ask_resolve(r, rec, default, by="unanswered",
                     reason="declared default, taken unanswered", channel="default")


def _ask_retry(r: Run, rec: Dict[str, Any], *, by: str,
               reason: Optional[str] = None) -> None:
    """A person puts the question back to its ``from`` groups (claunch-m5frn).

    The case: the group that should have answered could not -- a parent session
    that exited while it held the question -- and the ask fell to the person.
    Once that session is back (respawned, or its replacement started), the
    person can say ``retry`` instead of answering for them.

    Every routing record is reset, not just the group: the parent that died is
    a candidate again, so a retry that finds it still gone falls to the person
    again at once (``_drop_gone``/``plan_route`` see it as exited), and one
    that finds it back asks it. The history stays in the journal, not in the
    ask: ``skipped`` and ``passed`` would otherwise make the next routing pass
    treat the dead parent as already spent.

    The delivery is the routing pass's, not this call's: ``approve`` runs
    inside the state lock and the responders are read from the roster outside
    it (:mod:`.asks.route`)."""
    _withdraw(r, rec, f"put back to its candidates by {by}")
    rec["retries"] = int(rec.get("retries") or 0) + 1
    rec["retry_reason"] = reason
    _to_parent_settle(rec, f"put back to its candidates by {by}")
    rec["group"] = 0
    rec["asked"], rec["deadline"], rec["retry_at"] = [], None, None
    rec["abstained"], rec["passed"], rec["skipped"] = [], {}, []
    rec["reminded"], rec["extensions"], rec["deferrals"] = [], 0, 0
    rec["resolution"] = RES_ROUTING
    r.emit("ask_retried", ask=rec["id"], node=rec["node"], instance=rec["instance"],
           by=by, reason=reason, count=rec["retries"])
    _ask_sync_approval(r, rec)


def _to_parent_pending(rec: Dict[str, Any]) -> bool:
    """Whether a person handed ``rec`` to the driver's parent and the parent
    has not settled it yet (claunch-17ytf)."""
    return bool((rec.get("to_parent") or {}).get("pending"))


def _to_parent_settle(rec: Dict[str, Any], why: str) -> None:
    """A pending hand-over ends without the parent's answer (it abstained,
    ran out its time, exited, or a person moved the question on): the record
    stays on the ask for the journal and the card, marked as returned."""
    tp = rec.get("to_parent")
    if isinstance(tp, dict) and tp.get("pending"):
        tp["pending"] = False
        tp["returned"] = {"reason": why, "at": store_mod.utcnow()}


def _to_parent_answered(rec: Dict[str, Any], decision: str, *, by: str,
                        reason: Optional[str]) -> bool:
    """The parent answered a question a person handed to it: record that on
    the hand-over, so the person sees who settled their card and with what
    (claunch-17ytf, review m-4bb40680 item 1). Returns whether it applied."""
    if not _to_parent_pending(rec):
        return False
    tp = rec["to_parent"]
    tp["pending"] = False
    tp["answered"] = {"decision": decision, "by": by, "reason": reason,
                      "at": store_mod.utcnow()}
    return True


def _fell_why(rec: Dict[str, Any]) -> Dict[str, str]:
    """Why ``rec`` fell to a person, as the hand-over records it for the
    parent (review m-4bb40680 item 2): ``timeout`` when a routed group ran
    out its deadline, ``no-candidate`` when no group could be asked, with the
    routing's own reasons as the detail."""
    reasons = [str(x.get("reason") or "") for x in rec.get("skipped") or []
               if x.get("reason")]
    timed_out = any(x.startswith("no answer from ") for x in reasons)
    kind = "timeout" if timed_out else "no-candidate"
    detail = "; ".join(reasons[-3:]) or "the ask names no candidate group"
    return {"kind": kind, "detail": detail}


def _ask_to_parent_available(r: Run, rec: Dict[str, Any]) -> bool:
    """Whether ``to-parent`` is open on this ask: it fell to a person, the
    driving session has a parent, and the ask's own options leave the name
    free (as ``retry`` does)."""
    return (rec.get("resolution") == RES_HUMAN and bool(driver_parent_of(r.state))
            and not _ask_names(rec, ASK_TO_PARENT))


def _ask_to_parent(r: Run, rec: Dict[str, Any], *, by: str,
                   reason: Optional[str] = None) -> None:
    """A person hands the question to the driver's spawn parent
    (claunch-17ytf). The routing pass asks the parent directly
    (``asks.plan_route``, ``direct: parent``) for the ask's ``timeout``; its
    answer closes the ask like any responder's, its abstention or silence
    returns the question to the person (``_ask_escalate``).

    The ``from`` groups are not touched and not asked again: they were spent
    before the question fell to the person. Whether the parent is live is the
    daemon's reading, checked by the caller before this runs."""
    parent = driver_parent_of(r.state)
    rec["to_parent"] = {"pending": True, "parent": parent, "by": by, "reason": reason,
                        "at": store_mod.utcnow(), "fell": _fell_why(rec)}
    rec["asked"], rec["deadline"], rec["retry_at"] = [], None, None
    rec["abstained"], rec["passed"] = [], {}
    rec["reminded"], rec["extensions"], rec["deferrals"] = [], 0, 0
    rec["resolution"] = RES_ROUTING
    r.emit("ask_to_parent", ask=rec["id"], node=rec["node"], instance=rec["instance"],
           by=by, reason=reason, parent=parent)
    _ask_sync_approval(r, rec)


def _ask_unroutable(r: Run, rec: Dict[str, Any], problem: str, meshes: List[str]) -> None:
    """Every group ran out because the roster could not be read as a pool --
    several meshes and none named, no membership, no daemon -- and the ask
    declares ``on_unroutable``: the task finishes with that outcome instead of
    taking ``otherwise`` (claunch-5itbf). ``otherwise`` answers "nobody holds
    the role"; this is "nobody could be looked for", and the definition
    decides what that means (improv-worker-v2 puts it to the agent as a
    choice, so the skipped review is a recorded decision, not a default)."""
    iid = rec["instance"]
    outcome = str(rec["on_unroutable"])
    rec["asked"], rec["deadline"], rec["retry_at"] = [], None, None
    rec["status"] = "unroutable"
    rec["closed"] = store_mod.utcnow()
    r.state["approvals"] = [a for a in r.state.get("approvals") or []
                            if not (a.get("kind") == "ask" and a.get("ask") == rec["id"])]
    r.emit("fallback", decision="ask", ask=rec["id"], node=rec["node"], instance=iid,
           cause=problem, route=f"ask -> {outcome}")
    if iid not in r.inst:
        return
    value: Dict[str, Any] = {"reason": problem, "ask": rec["id"],
                             "mesh": mesh_of(r.state) or None}
    if meshes:
        value["meshes"] = list(meshes)
    _complete(r, iid, outcome, value)


def _withdraw(r: Run, rec: Dict[str, Any], why: str,
              skip: Tuple[str, ...] = ()) -> None:
    """Responders that still had ``rec``'s question are told it is closed
    (sent after the lock is released)."""
    pending = [dict(e) for e in rec.get("asked") or []
               if e.get("session") not in skip
               and e.get("session") not in (rec.get("abstained") or [])]
    if rec.get("resolution") != RES_ASKED or not pending or not rec.get("mesh"):
        return
    r.withdrawals.append({
        "ask": rec["id"], "instance": rec.get("instance"), "node": rec.get("node"),
        "label": rec.get("label"), "decision": why, "workflow": r.state.get("workflow"),
        "mesh": rec.get("mesh"), "prompt": rec.get("prompt"), "pending": pending,
        "reason_kind": "closed",
    })
    r.emit("ask_withdrawn", ask=rec["id"], node=rec.get("node"), reason=why,
           to=[e.get("handle") for e in pending])


#: ``(answered, sender=...)`` -- how withdraw notices go out; ``None`` is
#: :func:`.asks.default_withdraw` (the mesh). Tests replace it.
WITHDRAW_FN: Optional[Callable[..., Any]] = None


def _send_withdrawals(items: List[Dict[str, Any]], sender: str) -> None:
    fn = WITHDRAW_FN
    if fn is None:
        from . import asks as asks_mod
        fn = asks_mod.default_withdraw
    for item in items:
        try:
            fn(item, sender=sender)
        except Exception:  # noqa: BLE001 - a notice; the state is recorded
            pass


def _ask_escalate(r: Run, rec: Dict[str, Any], why: str) -> None:
    """The group that had the question produced no answer: the next one."""
    _withdraw(r, rec, why)
    who = ", ".join(e.get("handle") or e.get("session") or "?" for e in rec.get("asked") or [])
    rec.setdefault("skipped", []).append(
        {"group": rec.get("group"), "candidate": who or "nobody", "reason": why})
    if _to_parent_pending(rec):
        # The parent a person handed the question to did not answer it: it
        # goes back to that person, not on to any ``from`` group -- those
        # were spent before the hand-over (claunch-17ytf).
        _ask_fall(r, rec, f"{why}; handed to the parent by a person, so it returns to a person")
        return
    if rec.get("single"):
        # A single-responder group (asks.SINGLE_RESPONDER_ROLES) asked one
        # member: the next untried member of the same group is asked before
        # the question leaves it. Routing skips the group once nobody is left
        # in it (claunch-v0h29.1).
        group = int(rec.get("group") or 0)
        passed = rec.get("passed") or {}
        if passed.get("group") != group:
            passed = {"group": group, "handles": []}
        passed["handles"] = list(passed["handles"]) + [
            e.get("handle") for e in rec.get("asked") or [] if e.get("handle")]
        rec["passed"] = passed
        rec["asked"], rec["deadline"], rec["retry_at"] = [], None, None
        rec["abstained"] = []
        rec["resolution"] = RES_ROUTING
        _ask_sync_approval(r, rec)
        return
    rec["group"] = int(rec.get("group") or 0) + 1
    rec["asked"], rec["deadline"], rec["retry_at"] = [], None, None
    rec["abstained"] = []
    if rec["group"] >= len(rec.get("from") or []):
        _ask_fall(r, rec, f"{why}; no candidate group left")
        return
    rec["resolution"] = RES_ROUTING
    _ask_sync_approval(r, rec)


def _ask_decision(rec: Dict[str, Any], decision: Optional[str], *,
                  allow_abstain: bool = False) -> str:
    """The option ``decision`` names, compared without case on both sides;
    returns the option's own spelling (``LGTM`` stays ``LGTM``)."""
    choice = str(decision or "").strip().casefold()
    names = [o["name"] for o in _ask_choices(rec)]
    for name in names:
        if str(name).casefold() == choice:
            return name
    if allow_abstain and choice == ASK_ABSTAIN:
        return ASK_ABSTAIN
    extra = f", or {ASK_ABSTAIN!r} if you have no basis to decide" if allow_abstain else ""
    raise FlowError(f"unknown decision {decision!r} for {rec['id']} -- answer with one of: "
                    f"{', '.join(names)}{extra}")


def _ask_need_reason(rec: Dict[str, Any], choice: str, reason: Optional[str], *,
                     by_user: bool = False) -> None:
    """An agent's or a responder's answer must carry the reason the ask asks
    for; a person's never has to (docs 2.11) -- except for an option that
    declares ``input: required`` (claunch-9wghc), whose text is what the run
    reads next, from whoever answers."""
    _option_input_check(_ask_choices(rec), choice, reason, rec.get("id") or "ask")
    if (by_user or rec.get("brief") is None or str(reason or "").strip()
            or choice == ASK_ABSTAIN):
        return
    if choice == q_mod.REFRAME:
        raise FlowError(f"'{q_mod.REFRAME}' needs a reason: say what the options miss, so the "
                        f"question can be framed again")
    if rec.get("require_reason"):
        raise FlowError(f"{rec['id']} needs a reason with the answer: say what you looked at "
                        f"to choose {choice!r}")


def _option_input_check(options: List[Dict[str, Any]], choice: str, reason: Optional[str],
                        where: str) -> None:
    """Refuse ``choice`` with no text when its option declares ``input:
    required`` (frontend.OPTION_INPUTS, claunch-9wghc). Applies to every
    caller, a person included: the declaration says the next step reads the
    text, so an answer without it could only be sent back."""
    for opt in options or []:
        if str(opt.get("name") or "").lower() != str(choice or "").lower():
            continue
        if opt.get("input") == "required" and not str(reason or "").strip():
            what = opt.get("input_label") or "the text this option needs"
            raise FlowError(f"{where}: option {opt.get('name')!r} needs input with the answer "
                            f"(the reason): {what}")
        return


def option_view(opt: Dict[str, Any]) -> Dict[str, Any]:
    """An option's ``input`` / ``input_label`` / ``by`` for status payloads --
    only the keys it declares, so a payload for an older chart is unchanged.
    ``by: user`` tells the dashboard and CLI the option is a person's alone
    (claunch-fnu6g E); the engine enforces it (:func:`answer`, :func:`approve`),
    the payload only shows it."""
    out: Dict[str, Any] = {}
    if opt.get("input"):
        out["input"] = opt["input"]
    if opt.get("input_label"):
        out["input_label"] = opt["input_label"]
    if opt.get("by"):
        out["by"] = opt["by"]
    return out


#: The workspace gate's node label and its two tree-changing answers
#: (claunch-fnu6g E). The daemon-side effect belongs on the answer, not on a
#: workflow step: an agent step that could grant itself co-writer ship or take
#: a tree over is exactly what the gate exists to prevent.
WORKSPACE_GATE_LABEL = "workspace-gate"
GATE_OPTION_OVERRIDE = "override"
GATE_OPTION_TAKE_OVER = "take-over"


def _gate_tree_effect(r: Run, rec: Dict[str, Any], decision: str, *, by: str,
                      channel: str) -> None:
    """Apply the tree-record change a workspace-gate answer stands for.

    ``override`` grants the run's session co-writer on the tree it stands in
    -- from a person, or from the tree's owner answering the question it was
    asked; ``take-over`` makes the driver the owner, and only a person ever
    reaches it (``approve``/``answer`` refuse it to every other answerer, by
    ``by: user``). A tree with no record (the main checkout) is left alone.
    A failure here never undoes the recorded answer: the decision is the
    person's or the owner's, and the record write is bookkeeping."""
    if rec.get("label") != WORKSPACE_GATE_LABEL:
        return
    if decision not in (GATE_OPTION_OVERRIDE, GATE_OPTION_TAKE_OVER):
        return
    if decision == GATE_OPTION_OVERRIDE and channel not in ("human", "responder"):
        return
    driver = driver_of(r.state)
    if not driver:
        return
    try:
        from ..daemon import tree_access

        tree = str(r.store.cwd)
        if decision == GATE_OPTION_TAKE_OVER:
            tree_access.take_over(tree, driver, by=by)
        else:
            tree_access.grant_co_writer(tree, driver, by=by)
    except Exception:  # noqa: BLE001 - the answer stands; a record may not
        log.debug("workspace gate tree effect failed", exc_info=True)
        return
    r.emit("workspace_tree_effect", ask=rec.get("id"), node=rec.get("node"),
           decision=decision, session=driver, by=by, channel=channel)


def _ask_resolve(r: Run, rec: Dict[str, Any], decision: str, *, by: str,
                 reason: Optional[str], channel: str) -> None:
    iid = rec["instance"]
    rec["status"] = "answered"
    rec["closed"] = store_mod.utcnow()
    rec["answer"] = {"decision": decision, "by": by, "reason": reason, "channel": channel}
    if channel == "responder" and _to_parent_answered(rec, decision, by=by, reason=reason):
        rec["answer"]["via"] = ASK_TO_PARENT
    _gate_tree_effect(r, rec, decision, by=by, channel=channel)
    r.state["approvals"] = [a for a in r.state.get("approvals") or []
                            if not (a.get("kind") == "ask" and a.get("ask") == rec["id"])]
    r.emit("ask_answered", ask=rec["id"], node=rec["node"], instance=iid, decision=decision,
           by=by, reason=reason, channel=channel)
    if iid not in r.inst:
        return
    value = {"decision": decision, "reason": reason, "by": by, "ask": rec["id"]}
    if rec.get("brief") is not None:
        value["brief"] = rec["brief"]
        if decision == q_mod.REFRAME:
            value.pop("decision")
            _complete(r, iid, q_mod.REFRAME, value)
            return
    if rec.get("kind") == "decision":
        opt = next(o for o in rec["options"] if o["name"] == decision)
        _complete(r, iid, opt.get("outcome") or decision, value)
        return
    if decision == ASK_APPROVE:
        r.inst[iid]["await"] = AW_TASK
        return
    _complete(r, iid, rec.get("on_decline") or ASK_DECLINED, value)


def _expire_asks(r: Run) -> bool:
    """Asked groups past their deadline move on (``ask_timeout``)."""
    moved = False
    for rec in list((r.state.get("asks") or {}).values()):
        if rec.get("status") != "open" or rec.get("resolution") != RES_ASKED:
            continue
        if rec.get("deadline") is None:
            continue
        if r.now < float(rec["deadline"]):
            _ask_remind(r, rec)
            continue
        who = [e.get("handle") or e.get("session") for e in rec.get("asked") or []]
        r.emit("ask_timeout", ask=rec["id"], node=rec["node"], instance=rec["instance"],
               group=rec.get("group"), asked=who, timeout=rec.get("timeout"))
        # Who ran out of time stays on the record (claunch-az237.29): a later
        # question of the same node in this run skips the group that had it
        # instead of spending another deadline of the same length on it
        # (``asks.plan_route``'s ``expired``). Handles, not sessions -- that
        # is what routing excludes by.
        rec["expired"] = list(dict.fromkeys(
            [*(rec.get("expired") or []),
             *(e.get("handle") for e in rec.get("asked") or [] if e.get("handle"))]))
        # _ask_escalate tells the responders the question moved on
        _ask_escalate(r, rec, f"no answer from {', '.join(map(str, who))} within "
                              f"{float(rec.get('timeout') or 0):g}s")
        moved = True
    return moved


def _ask_remind(r: Run, rec: Dict[str, Any]) -> None:
    """``ask.remind_before`` (claunch-yfgz4): once fewer than that many
    seconds of an asked group's deadline remain, the responders who have not
    abstained get one reminder. Answering closes the ask, so whoever is left
    in ``asked`` has not answered. ``rec['reminded']`` holds who was reminded
    for the current deadline; routing and an extension clear it.

    A reminder is a notice, not a move: it does not count toward the clock's
    moves, so it wakes nobody but the responders it goes to."""
    before = rec.get("remind_before")
    if not before or not rec.get("timeout") or float(before) >= float(rec["timeout"]):
        return  # undeclared, or a param-given timeout shorter than the window
    remaining = float(rec["deadline"]) - r.now
    if remaining >= float(before):
        return
    done = set(rec.get("reminded") or []) | set(rec.get("abstained") or [])
    due = [dict(e) for e in rec.get("asked") or [] if e.get("session") not in done]
    if not due:
        return
    rec["reminded"] = list(rec.get("reminded") or []) + [e.get("session") for e in due]
    r.emit("ask_reminded", ask=rec["id"], node=rec["node"], instance=rec["instance"],
           to=[e.get("handle") for e in due], remaining=round(remaining),
           deadline=rec["deadline"])
    if not rec.get("mesh"):
        return
    ext = rec.get("extend") or {}
    r.reminders.append({
        "ask": rec["id"], "instance": rec.get("instance"), "node": rec.get("node"),
        "label": rec.get("label"), "workflow": r.state.get("workflow"),
        "mesh": rec.get("mesh"), "pending": due, "remaining": remaining,
        "options": [o["name"] for o in _ask_choices(rec)],
        "extend": ({"seconds": ext.get("seconds"),
                    "left": int(ext.get("max") or 0) - int(rec.get("extensions") or 0)}
                   if ext else None),
    })


#: ``(item, sender=...)`` -- how reminders go out; ``None`` is
#: :func:`.asks.default_remind` (the mesh). Tests replace it.
REMIND_FN: Optional[Callable[..., Any]] = None


def _send_reminders(items: List[Dict[str, Any]], sender: str) -> None:
    fn = REMIND_FN
    if fn is None:
        from . import asks as asks_mod
        fn = asks_mod.default_remind
    for item in items:
        try:
            fn(item, sender=sender)
        except Exception:  # noqa: BLE001 - a notice; the state is recorded
            pass


def extend_ask(ask_id: str, reason: Optional[str], seconds: Optional[float] = None, *,
               by_session: str, cwd: Optional[str] = None, scope: Optional[str] = None,
               now: Optional[float] = None) -> Dict[str, Any]:
    """A responder asks for more time on a question it was asked
    (``flow_ask_extend``, claunch-yfgz4).

    Granted inside the ask's declared ``extend`` bounds without anyone's
    approval: at most ``extend.max`` requests per routing and at most
    ``extend.seconds`` each. ``reason`` is required and journaled
    (``ask_extended``). The caller's identity is its session, read by the MCP
    layer from the environment, and it must be one of the responders the
    question is with -- not the run's own session, not one that abstained.
    Anything else is refused and nothing changes."""
    receipt: Dict[str, Any] = {}

    def op(r: Run) -> None:
        rec = (r.state.get("asks") or {}).get(ask_id)
        if r.status not in LIVE_STATUSES or not rec or rec.get("status") != "open" \
                or rec.get("resolution") != RES_ASKED or rec.get("deadline") is None:
            raise FlowError(
                f"request {ask_id!r} has no deadline of yours to extend -- it was answered, "
                f"it moved on to another responder or a person, or the run left the task. "
                f"Nothing was changed")
        session = str(by_session or "").strip()
        if not session:
            raise FlowError("this call carries no session identity, so it cannot be "
                            "attributed; ask from a managed session")
        if session in (driver_of(r.state), str(r.state.get("scope") or "")):
            raise FlowError("this is your own run's question -- only the responder it was "
                            "asked of may ask for more time")
        mine = [e for e in rec.get("asked") or [] if e.get("session") == session]
        if not mine:
            who = ", ".join(e.get("handle") or "?" for e in rec.get("asked") or []) or "nobody"
            raise FlowError(f"{session!r} was not asked this -- it is with {who}")
        if session in (rec.get("abstained") or []):
            raise FlowError(f"you already abstained on {ask_id}; there is nothing to extend")
        why = str(reason or "").strip()
        if not why:
            raise FlowError("an extension needs a reason: say what you are still checking "
                            "and why it needs the time")
        ext = rec.get("extend") or {}
        if not ext:
            raise FlowError(f"{ask_id} does not allow extensions (its step declares no "
                            f"ask.extend); answer it, or abstain if you cannot judge it in "
                            f"time")
        used, cap = int(rec.get("extensions") or 0), int(ext.get("max") or 0)
        if used >= cap:
            raise FlowError(f"{ask_id} was already extended {used} time(s), the most this "
                            f"step allows ({cap}); answer it now, or abstain")
        most = float(ext.get("seconds") or 0)
        if seconds is None:
            add = most
        else:
            try:
                add = float(seconds)
            except (TypeError, ValueError):
                raise FlowError(f"seconds must be a number, got {seconds!r}") from None
            if add <= 0 or add > most:
                raise FlowError(f"seconds must be above 0 and at most {most:g} for {ask_id}")
        handle = str(mine[0].get("handle") or session)
        rec["deadline"] = float(rec["deadline"]) + add
        rec["extensions"] = used + 1
        # the new deadline gets its own reminder
        rec["reminded"] = []
        _ask_sync_approval(r, rec)
        r.emit("ask_extended", ask=ask_id, node=rec["node"], instance=rec["instance"],
               by=handle, by_session=session, reason=why, seconds=add,
               deadline=rec["deadline"], count=rec["extensions"], max=cap)
        receipt.update({"ask": ask_id, "as": handle, "seconds": add,
                        "deadline": _iso(rec["deadline"]),
                        "remaining": round(float(rec["deadline"]) - r.now),
                        "extensions_used": rec["extensions"], "extensions_max": cap,
                        "note": "deadline extended; answer with flow_answer before it"})
    _mutate(cwd, scope, now, op)
    return receipt


def _gate_sweep(r: Run) -> bool:
    """Close the gate asks whose gate is gone: the choice was taken or
    dropped, the request was answered, withdrawn or superseded. A gate ask is
    a question about a gate, and a question about something that no longer
    stands has no answer left to give -- its responders are told."""
    closed = False
    for rec in list((r.state.get("asks") or {}).values()):
        g = rec.get("gate") or {}
        if rec.get("status") != "open" or not g:
            continue
        target = g.get("target")
        why = None
        if target == GATE_CHOICE:
            inst = r.inst.get(str(g.get("instance") or ""))
            if not inst or inst.get("await") != AW_CHOOSE:
                why = "the choice is no longer waiting for a pick"
        elif target == GATE_MOVE:
            pending = pending_move(r.state)
            if pending is None or str(pending.get("id")) != str(g.get("instance")):
                why = "the request is no longer pending"
        else:
            why = f"the gate {target!r} is not one this build knows"
        if why and _gate_close(r, target=target, instance=str(g.get("instance")), why=why):
            closed = True
    return closed


def asks_to_route(r: Run) -> List[Dict[str, Any]]:
    """Open asks whose next candidate group has to be resolved now."""
    out = []
    for rec in (r.state.get("asks") or {}).values():
        if rec.get("status") == "open" and rec.get("resolution") == RES_ROUTING \
                and (rec.get("retry_at") is None or r.now >= float(rec["retry_at"])):
            out.append(rec)
    return out


def ask_apply_route(plans: List[Dict[str, Any]], *, cwd: Optional[str] = None,
                    scope: Optional[str] = None,
                    now: Optional[float] = None) -> List[Dict[str, Any]]:
    """Apply routing plans computed off a snapshot (:func:`.asks.route`).

    A plan is ``{ask, from_group, group, asked, skipped, defer?, wired?}``; it
    applies only to an ask that is still open, still routing and still at
    ``from_group`` (anything else moved it meanwhile). Returns the applied
    plans whose ask now has responders (the caller delivers the question)."""
    routed: List[Dict[str, Any]] = []

    def op(r: Run) -> None:
        if r.status not in LIVE_STATUSES or store_mod.recovery_held(r.state):
            return
        for plan in plans:
            rec = (r.state.get("asks") or {}).get(plan["ask"])
            if not rec or rec.get("status") != "open" or rec.get("resolution") != RES_ROUTING \
                    or int(rec.get("group") or 0) != int(plan["from_group"]):
                continue
            if plan.get("defer"):
                rec["deferrals"] = int(rec.get("deferrals") or 0) + 1
                rec["retry_at"] = r.now + ROSTER_RETRY
                r.emit("ask_deferred", ask=rec["id"], node=rec["node"], group=rec["group"],
                       reason=plan["defer"], count=rec["deferrals"])
                continue
            rec.setdefault("skipped", []).extend(plan.get("skipped") or [])
            for s in plan.get("skipped") or []:
                r.emit("fallback", decision="ask", ask=rec["id"], node=rec["node"],
                       instance=rec["instance"], cause=s.get("reason"),
                       route=f"group {s.get('group')} -> next group")
            if plan.get("wired"):
                rec["wired"] = list(plan["wired"])
            if plan.get("asked"):
                rec["group"] = int(plan["group"])
                rec["single"] = bool(plan.get("single"))
                rec["asked"] = list(plan["asked"])
                rec["mesh"] = plan.get("mesh") or rec.get("mesh")
                rec["resolution"] = RES_ASKED
                rec["deadline"] = r.now + float(rec["timeout"]) if rec.get("timeout") else None
                rec["retry_at"] = None
                # A new responder gets its own reminder and its own extensions
                # (claunch-yfgz4): both are counted per routing, like the
                # timeout they act on.
                rec["reminded"], rec["extensions"] = [], 0
                _ask_sync_approval(r, rec)
                r.emit("ask_routed", ask=rec["id"], node=rec["node"], instance=rec["instance"],
                       group=rec["group"], mesh=rec.get("mesh"),
                       to=[e.get("handle") for e in rec["asked"]], deadline=rec["deadline"])
                routed.append({**plan, "record": json.loads(json.dumps(rec)),
                               "workflow": r.state.get("workflow"),
                               "run": r.state.get("run_id")})
            elif plan.get("unroutable") and rec.get("on_unroutable"):
                rec["group"] = int(plan["group"])
                _ask_unroutable(r, rec, str(plan["unroutable"]), plan.get("meshes") or [])
            else:
                rec["group"] = int(plan["group"])
                reasons = [s.get("reason") for s in rec.get("skipped") or []]
                _ask_fall(r, rec, "no candidate could be asked: "
                          + ("; ".join(str(x) for x in reasons) or "none declared"))
    _mutate(cwd, scope, now, op)
    return routed


def _ask_how(iid: str, rec: Dict[str, Any]) -> str:
    res = rec.get("resolution")
    names = [o["name"] for o in _ask_choices(rec)]
    if rec.get("kind") == "decision":
        cli = f"'claunch cflow2 approve {iid} --option <{'|'.join(names)}>'"
        tool = f"flow_approve(node='{iid}', option=<{'|'.join(names)}>, reason)"
    else:
        cli = f"'claunch cflow2 approve {iid}' (or --decline --reason R)"
        tool = f"flow_approve(node='{iid}', reason) or with decline=true"
    if res == RES_ROUTING:
        return ("the question is being routed to "
                + " -> ".join(_cand_text(c) for c in rec.get("from") or [])
                + "; it moves on its own")
    if res == RES_ASKED:
        who = ", ".join(e.get("handle") or "?" for e in rec.get("asked") or [])
        return (f"asked {who} ({rec['id']}); their answer comes back on its own. A person "
                f"may answer first with {cli}")
    if res == RES_SELF:
        return f"nobody could be asked and the workflow leaves it to you: {tool}"
    retry = ""
    if _ask_retry_available(rec):
        retry = (f" If the session that should have answered is back (a parent that exited "
                 f"and was respawned), 'claunch cflow2 approve {iid} --option {ASK_RETRY}' "
                 f"puts the question back to {_cand_text(rec['from'][0])}"
                 f"{' and the groups after it' if len(rec['from']) > 1 else ''} instead of "
                 f"answering for it.")
    handover = ""
    if (rec.get("resolution") == RES_HUMAN and not _ask_names(rec, ASK_TO_PARENT)):
        handover = (f" A person may also hand it to the driving session's parent with "
                    f"'claunch cflow2 approve {iid} --option {ASK_TO_PARENT}' (when the run "
                    f"has one); the parent's silence or abstention brings it back.")
    return (f"a person decides: {cli} from a terminal that is not the run's own session, or "
            f"the web UI. Do not work around it; tell the user what is waiting. "
            f"{NUDGE_HINT}{retry}{handover}")


def parent_ask_how(view: Dict[str, Any], *, parent: str, scope: str,
                   otherwise: str = "") -> str:
    """What the driving session's *parent* may do about one ask, from the ask's
    own status view (``_describe_ask``'s dict, or a rail row carrying the same
    keys) -- the parent-facing sibling of :func:`_ask_how` (claunch-az237.21).

    Two doors exist and the state decides which one is live:

    * ``resolution: asked`` and the parent among the asked sessions -- the
      question was routed to it, so ``flow_answer(ask_id, decision, reason)``
      is the call that is accepted (``asks.answer_by_id`` -> ``runtime.answer``
      refuses anything not ``RES_ASKED``).
    * ``resolution: human`` (or ``asked`` with the parent not in the group) and
      the definition names the parent among its answerers (``from: [{role:
      parent}]``) -- ``flow_approve(node, option, scope=<child>, reason)``
      applies it through ``approve``'s ``CALLER_PARENT`` branch, and an option
      outside ``delegate.allow`` is refused to the parent and stays with the
      person (``_delegated_refusal``).

    No door: ``otherwise`` (the person-facing ``how``) is returned unchanged, so
    a caller can pass the existing sentence straight through.

    ``scope`` is the child run's scope, which is the value ``flow_approve``
    takes as ``scope=``. A reader that has no parent name passes ``parent=""``,
    and that returns ``otherwise`` for *both* doors: the routed branch needs a
    name to compare, and ``approve`` refuses a caller whose ``gate_authority``
    is empty (``only the driving session's parent (none) answers it``), so a
    sentence built without one would point at a door the engine shuts
    (claunch-az237.21 peer review, 9ba2d121b).
    """
    if not parent:
        return otherwise
    aid = str(view.get("ask") or "")
    iid = view.get("instance")
    names = [str(o.get("name") if isinstance(o, dict) else o)
             for o in view.get("options") or []]
    names = [n for n in names if n]
    allow = [str(x) for x in (view.get("delegate") or {}).get("allow") or []]
    asked = [str(x) for x in view.get("asked") or []]
    res = view.get("resolution")
    if res == RES_ASKED and parent and parent in asked:
        return (f"you ({parent}) are one of the sessions it was routed to: answer it with "
                f"flow_answer(ask_id={aid!r}, decision=<{'|'.join(names)}>, reason=...); "
                f"the answer moves the run on its own, and a person may answer first")
    if view.get("names_parent") and res in (RES_ASKED, RES_HUMAN):
        take = "|".join(allow) if allow else "|".join(names)
        tail = (f"an option outside {', '.join(allow)} is refused and stays with the person"
                if allow else "a person may still answer it")
        return (f"you ({parent}) may answer it: "
                f"flow_approve(node={iid!r}, option=<{take}>, scope={scope!r}, reason=...); "
                f"{tail}")
    return otherwise


#: How many settled hand-overs the status payload carries (newest first).
HANDED_SHOWN = 5


def handed_answers(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Questions a person handed to the driver's parent that the parent
    answered (claunch-17ytf, review m-4bb40680 item 1). The ask's card is gone
    once it is answered, so this is where the person reads who settled it and
    with what: the dashboard shows each as a note ("parent s1 answered
    request: ..."). Newest first, at most :data:`HANDED_SHOWN`."""
    out = []
    for rec in (state.get("asks") or {}).values():
        tp = rec.get("to_parent") or {}
        done = tp.get("answered")
        if not done:
            continue
        out.append({"ask": rec.get("id"), "instance": rec.get("instance"),
                    "node": rec.get("node"), "label": rec.get("label"),
                    "parent": tp.get("parent"), "handed_by": tp.get("by"),
                    "handed_at": tp.get("at"), "decision": done.get("decision"),
                    "by": done.get("by"), "reason": done.get("reason"),
                    "at": done.get("at")})
    out.sort(key=lambda x: str(x.get("at") or ""), reverse=True)
    return out[:HANDED_SHOWN]


def _describe_ask(r: Run, iid: str, node: ir.Node, rec: Dict[str, Any],
                  env: Dict[str, Any]) -> Dict[str, Any]:
    # The ask belongs to a task already under way, so its prompt comes from
    # the instance's frozen definition text (``_prompt_src``): a definition
    # replacement must not reword the question a person is being asked
    # (claunch-f1og0). The retry note stays out -- it is the task row's, not
    # the question's.
    closes_at = enclosing_deadline(r.inst, r.chart, iid)
    return {
        "instance": iid, "node": node.id, "label": shown_label(r.chart, node),
        "title": node.get("title"), "ask": rec["id"], "kind": rec.get("kind"),
        "prompt": rec.get("prompt"),
        "task_prompt": node_prompt(r, node, env, _src_of(r, iid)),
        "options": [{"name": o["name"], "description": o.get("description") or "",
                     **option_view(o)}
                    for o in _ask_choices(rec)],
        "resolution": rec.get("resolution"), "urgent": bool(rec.get("urgent")),
        "criteria": [str(c) for c in (rec.get("criteria") or [])],
        "asked": [e.get("handle") for e in rec.get("asked") or []],
        "deadline": rec.get("deadline"),
        # When the window around this gate closes: the enclosing ``timeout``
        # node's deadline (claunch-pgsuo.1). A *different* event from
        # ``deadline`` above, which is the routing group's clock and reads
        # ``None`` once the ask falls to a person -- so the two are never
        # merged under one name. Absent when no enclosing timeout bounds it.
        **({"closes_at": _iso(closes_at)} if closes_at is not None else {}),
        # Which options a delegated answerer -- the driver's parent -- may
        # take (claunch-vjp4y.2). Present only when the definition declared
        # ``ask.delegate``; it is shown with the question so the parent's
        # answer is a choice within known bounds (user decision).
        "delegate": rec.get("delegate"),
        # Whether the ask itself names the parent among its answerers
        # (``from: [{role: parent}]``). The parent's ``flow_approve`` door is
        # the definition's word, not the hierarchy's habit
        # (claunch-rbn72.3), and a parent-facing reader needs this to tell an
        # ask it may take from one that is the person's alone
        # (claunch-az237.21).
        "names_parent": _parent_declared(rec),
        # Whether a person may put this question back to its candidates
        # instead of answering it (``approve`` with ``retry``, claunch-m5frn):
        # it fell to them and names at least one group to put it back to.
        "retry": _ask_retry_available(rec),
        # Whether a person may hand this question to the driver's parent
        # (``approve`` with ``to-parent``, claunch-17ytf): the parent's name,
        # or None. Liveness is the daemon's reading, checked when it is used.
        "to_parent": driver_parent_of(r.state) if _ask_to_parent_available(r, rec) else None,
        # The hand-over on record, if a person used it: who, when, why the
        # question had fallen to them, and how it ended.
        "handed": rec.get("to_parent"),
        # when the ask was opened (``_open_ask``): the notification's age is
        # this stamp, not when a browser first saw the card (claunch-l9znm.1)
        "opened_at": rec.get("opened_at"),
        # seconds after ``opened_at`` before the dashboard raises a notice for
        # a question a routed responder still holds (claunch-az237.9)
        "notify_after": rec.get("notify_after"),
        "skipped": [s.get("reason") for s in rec.get("skipped") or []],
        "route": _ask_route(rec),
        "because": rec.get("because"),
        "how": _ask_how(iid, rec),
        **(_ask_question(r, rec) if rec.get("brief") is not None else {}),
    }


def _ask_names(rec: Dict[str, Any], name: str) -> bool:
    """Whether the ask's own options already use ``name``."""
    return any(str(o.get("name") or "").casefold() == name.casefold()
               for o in _ask_choices(rec))


def _ask_retry_available(rec: Dict[str, Any]) -> bool:
    """Whether ``retry`` is open on this ask (claunch-m5frn): it fell to a
    person and names at least one group to put the question back to. A
    question that never named anyone has nothing to retry, and one whose own
    options already answer ``retry`` keeps that name -- the control is only
    where the name is free (improv-worker-v2's pr-or-local asks ``retry``)."""
    return (rec.get("resolution") == RES_HUMAN and bool(rec.get("from"))
            and not _ask_names(rec, ASK_RETRY))


def _ask_question(r: Run, rec: Dict[str, Any]) -> Dict[str, Any]:
    """A brief ask's question for status payloads (docs 2.10): the text the
    CLI and the mesh show, and ``question`` (``question.to_json``) for the web UI."""
    out = {"format": rec.get("format"), "brief": rec.get("brief"),
           "question_text": rec.get("question_text"), "intro": rec.get("intro") or "",
           "require_reason": bool(rec.get("require_reason"))}
    decl = ((r.chart.meta or {}).get("question_types") or {}).get(str(rec.get("format")))
    if decl is not None:
        out["question"] = q_mod.to_json(rec["brief"], decl)
    return out


def approve(node: Optional[str] = None, *, decision: Optional[str] = None,
            decline: bool = False, reason: Optional[str] = None,
            caller: str = CALLER_USER, by: Optional[str] = None,
            cwd: Optional[str] = None, scope: Optional[str] = None,
            now: Optional[float] = None) -> Dict[str, Any]:
    """Answer an open ask as a person (``caller`` user: the CLI, the web UI)
    or as the driver (``caller`` agent: flow_approve, only once the ask fell
    through to ``otherwise: self``).

    ``caller`` may also be ``CALLER_PARENT``: the driving session's parent
    answering a gate only a person was left to take (claunch-rbn72). The
    three doors onto a person's gate -- ``select``, ``resolve_move`` and this
    one -- then admit the same hand, which is what the workflow prose already
    promised for ``end-decision``/``release-decision`` (claunch-7vf2z). The
    allow list (``rec['delegate']['allow']``) still binds it: a pick outside
    the list is journaled and dropped to the person, exactly as a
    ``flow_answer`` on a routed ask is.

    ``decision`` is an option name (an ask with ``options``) or approve /
    decline; ``decline`` is shorthand for the latter. The payload's
    ``answered`` names the responders that still had the question, so the
    caller can tell them it is closed (:func:`.asks.withdraw`)."""
    answered: Dict[str, Any] = {}
    refusal: Dict[str, Any] = {}

    acc_state = None
    try:
        acc_state = (RunStore(cwd, scope).load_state().get("acceptance") or {}).get("status")
    except StoreError:
        pass
    if acc_state == "failed" and node in (None, "", HOLD_ACCEPTANCE):
        if caller != CALLER_USER:
            raise FlowError("the run's acceptance check failed; a person accepts it anyway "
                            "('claunch cflow2 approve acceptance') or you fix what failed "
                            "and call flow_status, which checks again")
        payload = accept_anyway(reason, by=by or CALLER_USER, cwd=cwd, scope=scope, now=now)
        payload["answered"] = {"acceptance": "waived"}
        return payload

    def op(r: Run) -> None:
        _require_progress(r)
        parent = caller == CALLER_PARENT
        if parent and gate_authority(r.state, by or "") != CALLER_PARENT:
            # the same hand `select` and `resolve_move` check: only the parent
            # recorded on the run, never the driver and never a sibling
            raise FlowError(
                f"{by or 'this caller'} may not answer this run's ask: it is the user's, "
                f"and only the driving session's parent "
                f"({driver_parent_of(r.state) or 'none'}) answers it in the hierarchy")
        if caller != CALLER_USER:
            _require_no_move_request(r)
        iid = _find(r, node, (AW_APPROVAL,), "ask")
        rec = r.state["asks"][r.inst[iid]["frame"]["ask"]]
        if caller != CALLER_USER and not parent and rec.get("resolution") != RES_SELF:
            raise FlowError(
                f"{rec['id']} on task {rec.get('label') or rec['node']} is not yours to "
                f"answer -- {_ask_how(iid, rec)}. A run cannot approve its own ask; only "
                f"an ask whose candidates all fell through to 'otherwise: self' is the "
                f"driver's")
        if parent and not _parent_declared(rec):
            # The ask's own ``from`` says who answers it (claunch-rbn72.3). A
            # question that never named the parent is the person's and the
            # driver's to answer -- the parent's door on it was this
            # function's habit, not the definition's word.
            raise FlowError(
                f"{rec['id']} on task {rec.get('label') or rec['node']} does not name the "
                f"parent among its answerers (from: "
                f"{', '.join(_cand_text(c) for c in rec.get('from') or []) or 'none'}); "
                f"it is the person's to answer. Nothing was applied")
        if decline and decision not in (None, ASK_DECLINE):
            raise FlowError("give --decline or a decision, not both")
        choice = decision if decision is not None else (
            ASK_DECLINE if decline else (ASK_APPROVE if rec.get("kind") == "approval" else None))
        if choice is None:
            raise FlowError(f"{rec['id']} is a decision: name an option "
                            f"({', '.join(o['name'] for o in _ask_choices(rec))})")
        if str(choice).strip().casefold() == ASK_RETRY and not _ask_names(rec, ASK_RETRY):
            # A person's control, never an answer: the question goes back to
            # its candidates instead of being settled (claunch-m5frn). It is
            # meaningful only where it fell to the person -- while a group is
            # still asked, the routing moves the question on its own. An ask
            # whose own options name ``retry`` keeps that name for itself
            # (improv-worker-v2's pr-or-local answers ``retry``), and this
            # branch then never runs.
            if caller != CALLER_USER:
                raise FlowError(f"{ASK_RETRY!r} is the person's control on {rec['id']}: a "
                                f"parent or the driver answers the question or leaves it "
                                f"where it stands")
            if not rec.get("from"):
                raise FlowError(f"{rec['id']} declares no candidate groups to retry: "
                                f"it was never put to anyone but a person")
            if rec.get("resolution") != RES_HUMAN:
                raise FlowError(f"{rec['id']} has not fallen to a person (it is "
                                f"{rec.get('resolution')!r}); the routing still moves it on "
                                f"its own. Answer it, or wait for its group to run out")
            who = by or CALLER_USER
            _ask_retry(r, rec, by=who, reason=reason)
            answered.update({
                "ask": rec["id"], "instance": iid, "node": rec["node"],
                "label": rec.get("label"), "decision": ASK_RETRY,
                "workflow": r.state.get("workflow"), "mesh": rec.get("mesh"),
                "prompt": rec.get("prompt"), "pending": [],
            })
            return
        if str(choice).strip().casefold() == ASK_TO_PARENT \
                and not _ask_names(rec, ASK_TO_PARENT):
            # A person's control beside ``retry`` (claunch-17ytf): hand the
            # question to the driver's spawn parent instead of answering it.
            if caller != CALLER_USER:
                raise FlowError(f"{ASK_TO_PARENT!r} is the person's control on {rec['id']}: "
                                f"a parent or the driver answers the question or leaves it "
                                f"where it stands")
            if rec.get("resolution") != RES_HUMAN:
                raise FlowError(f"{rec['id']} has not fallen to a person (it is "
                                f"{rec.get('resolution')!r}); the routing still moves it on "
                                f"its own. Nothing was applied")
            if not driver_parent_of(r.state):
                raise FlowError(f"{rec['id']}: the driving session has no parent session to "
                                f"hand the question to; answer it here. Nothing was applied")
            who = by or CALLER_USER
            _ask_to_parent(r, rec, by=who, reason=reason)
            answered.update({
                "ask": rec["id"], "instance": iid, "node": rec["node"],
                "label": rec.get("label"), "decision": ASK_TO_PARENT,
                "parent": driver_parent_of(r.state),
                "workflow": r.state.get("workflow"), "mesh": rec.get("mesh"),
                "prompt": rec.get("prompt"), "pending": [],
            })
            return
        choice = _ask_decision(rec, choice)
        _ask_need_reason(rec, choice, reason, by_user=caller == CALLER_USER)
        handle = (by or CALLER_USER) if caller != CALLER_AGENT else "driver"
        if caller != CALLER_USER and _person_only_option(rec, choice):
            # A ``by: user`` option is the person's alone (claunch-fnu6g E):
            # the driver on an ``otherwise: self`` fallback and the parent
            # are both refused, and the refusal is journaled before it is
            # raised so the run is exactly as it stood plus the record.
            r.emit("ask_person_only_refused", ask=rec["id"], node=rec["node"],
                   instance=iid, decision=choice, by=handle, by_session=handle,
                   reason=reason, channel="parent" if parent else "self")
            refusal.update(
                why=(f"{choice!r} is a person's option on {rec['id']} "
                     f"(by: {ir.OPTION_BY_USER}); nothing was applied and the question "
                     f"stays where it stands"),
                ask=rec["id"])
            return
        if parent and _delegated_refusal(r, rec, choice, session=by or ""):
            # A delegated answerer's pick outside ``delegate.allow``: not
            # applied, and the question stays where it stands -- with the
            # person, since that is the only group an approve can reach.
            # Recorded the same way a flow_answer's refusal is, then refused
            # to the caller rather than silently dropped.
            allow = list((rec.get("delegate") or {}).get("allow") or [])
            r.emit("ask_delegated_refused", ask=rec["id"], node=rec["node"],
                   instance=iid, decision=choice, by=handle, by_session=handle,
                   reason=reason, allow=allow, channel="parent")
            # Raised after the run is saved: a raise in here would roll the
            # journal entry back with the rest of the write, leaving the
            # refusal unrecorded (the same trap ``deferred_error`` exists for).
            refusal.update(
                why=f"{choice!r} is not one of the options {handle} may take on "
                    f"{rec['id']} ({', '.join(allow)}); nothing was applied and the "
                    f"question stays with the person",
                ask=rec["id"])
            return
        answered.update({
            "ask": rec["id"], "instance": iid, "node": rec["node"], "label": rec.get("label"),
            "decision": choice, "workflow": r.state.get("workflow"),
            "mesh": rec.get("mesh"), "prompt": rec.get("prompt"),
            "pending": [dict(e) for e in rec.get("asked") or []]
            if rec.get("resolution") == RES_ASKED else [],
        })
        if parent:
            # the question may be held by a routed group (the parent itself,
            # or a reviewer group before it fell through): that group is told
            # it is closed, as a person's answer does.
            _withdraw(r, rec, f"answered by {handle}: {choice}")
            _ask_resolve(r, rec, choice, by=handle, reason=reason, channel="parent")
            return
        who = by or (CALLER_USER if caller == CALLER_USER else "driver")
        _ask_resolve(r, rec, choice, by=who, reason=reason,
                     channel="human" if caller == CALLER_USER else "self")
    _mutate(cwd, scope, now, op)
    if refusal:
        # The journal entry is saved; now refuse the caller. Nothing else was
        # written, so the run is exactly as it stood -- plus the record that
        # this hand tried to overreach.
        raise FlowError(refusal["why"])
    payload = status(cwd=cwd, scope=scope, now=now, tick=False)
    payload["answered"] = answered
    return payload


def _parent_declared(rec: Dict[str, Any]) -> bool:
    """Whether the ask itself names the driving session's parent among its
    answerers (``from: [{role: parent}]``), so the parent's answer is the
    definition's word and not this engine's habit (claunch-rbn72.3).

    ``rec['from']`` is already normalised when the ask opens
    (:func:`_ask_spec`), so an ask stored before this change answers the same
    way as one opened today. An ask with no ``from`` at all is the person's:
    it never named anyone."""
    role = PARENT_ROLE
    return any(str((c or {}).get("role") or "").lower() == role
               for c in rec.get("from") or [])


def _delegated_refusal(r: Run, rec: Dict[str, Any], choice: str, *, session: str) -> bool:
    """Whether this answer must be refused instead of applied: a *delegated*
    answerer picked an option outside the ask's ``delegate.allow``.

    Only the driver's parent session is restricted (``gate_authority`` says
    ``CALLER_PARENT``); a person, and any responder of a routed group, is
    not. ``abstain`` and ``reframe`` always pass: they say "not mine to
    decide" and "these options do not fit", which a bounded answerer must
    still be able to say."""
    allow = (rec.get("delegate") or {}).get("allow") or []
    if not allow or choice in (ASK_ABSTAIN, q_mod.REFRAME):
        return False
    if gate_authority(r.state, session) != CALLER_PARENT:
        return False
    return str(choice).casefold() not in {str(a).casefold() for a in allow}


def answer(ask_id: str, decision: str, reason: Optional[str] = None, *,
           by_session: str, cwd: Optional[str] = None, scope: Optional[str] = None,
           now: Optional[float] = None) -> Dict[str, Any]:
    """A responder session's answer to an ask it was asked (flow_answer).

    ``by_session`` is the answering session's name, read by the MCP layer from
    the environment the daemon exported (``CLAUNCH_SESSION``), never from the
    call's arguments. Authority is membership in the group recorded when the
    question was routed; the run's own session can never answer it.
    ``abstain`` passes the question to the next group."""
    receipt: Dict[str, Any] = {}

    def op(r: Run) -> None:
        rec = (r.state.get("asks") or {}).get(ask_id)
        if r.status not in LIVE_STATUSES or not rec or rec.get("status") != "open" \
                or rec.get("resolution") != RES_ASKED:
            raise FlowError(
                f"request {ask_id!r} is not open for an answer any more -- it was answered, "
                f"it moved on to another group or a person, or the run left the task. "
                f"Nothing was applied")
        session = str(by_session or "").strip()
        if not session:
            raise FlowError("this call carries no session identity, so it cannot be "
                            "attributed; answer from a managed session")
        if session in (driver_of(r.state), str(r.state.get("scope") or "")):
            raise FlowError("this is your own run -- a task cannot approve itself. That is "
                            "the point of delegating the decision")
        _require_progress(r)
        mine = [e for e in rec.get("asked") or [] if e.get("session") == session]
        if not mine:
            who = ", ".join(e.get("handle") or "?" for e in rec.get("asked") or []) or "nobody"
            raise FlowError(f"{session!r} was not asked this -- it is with {who}")
        if session in (rec.get("abstained") or []):
            raise FlowError(f"you already abstained on {ask_id}; the others asked may still "
                            f"answer")
        handle = str(mine[0].get("handle") or session)
        choice = _ask_decision(rec, decision, allow_abstain=True)
        _ask_need_reason(rec, choice, reason)
        # No "prompt": the responder read the question already (its mesh
        # message or flow_asks), and the receipt only says what was recorded
        # (claunch-trh9f.8).
        receipt.update({"ask": ask_id, "decision": choice, "reason": reason, "as": handle,
                        "workflow": r.state.get("workflow"), "task": rec.get("label")
                        or rec["node"]})
        refused = _delegated_refusal(r, rec, choice, session=session)
        person_only = _person_only_option(rec, choice)
        if choice == ASK_ABSTAIN or refused or person_only:
            channel = "responder"
            if refused:
                # A delegated answerer's pick outside the declared allow list
                # is not applied: it is recorded and counted as that
                # answerer's abstention, so the question goes on to the rest
                # of its group and then to a person (user decision, thread
                # th-ea5c7c: no retry).
                r.emit("ask_delegated_refused", ask=ask_id, node=rec["node"],
                       instance=rec["instance"], decision=choice, by=handle,
                       by_session=session, reason=reason,
                       allow=list((rec.get("delegate") or {}).get("allow") or []),
                       channel="responder")
            if person_only:
                # A person's option (``by: user``, claunch-fnu6g E): the
                # answerer is a routed session, never a person, so the pick
                # is not applied. Recorded the same way a delegate refusal
                # is -- a journal event plus this answerer's abstention -- so
                # the question moves on to the person instead of being lost.
                r.emit("ask_person_only_refused", ask=ask_id, node=rec["node"],
                       instance=rec["instance"], decision=choice, by=handle,
                       by_session=session, reason=reason, channel="responder")
            r.emit("ask_answered", ask=ask_id, node=rec["node"], instance=rec["instance"],
                   decision=ASK_ABSTAIN, by=handle, by_session=session, reason=reason,
                   channel=channel)
            # one member's abstention leaves the question with the rest of
            # its group; it moves on when every member abstained (or the
            # group's deadline passes) -- to the group's next untried member
            # when the group asks one at a time, else to the next group
            rec.setdefault("abstained", []).append(session)
            asked = {e.get("session") for e in rec.get("asked") or []}
            why = "every responder of the group abstained"
            if refused:
                why = (f"{handle} chose {choice!r}, which is not in this ask's delegate.allow "
                       f"({', '.join((rec.get('delegate') or {}).get('allow') or [])}); "
                       f"recorded as its abstention")
            if person_only:
                why = (f"{handle} chose {choice!r}, which only a person may take on this "
                       f"ask (by: {ir.OPTION_BY_USER}); recorded as its abstention")
            if asked <= set(rec["abstained"]):
                _ask_escalate(r, rec, why
                              + (f" (last: {handle}: {reason})" if reason else ""))
                receipt["moved"] = True
                receipt["note"] = ("recorded as an abstention; everyone asked abstained, so "
                                   "the question moved on to the next candidate (or to "
                                   "its fallback)")
            else:
                receipt["moved"] = False
                receipt["note"] = ("recorded as an abstention; the others asked with you may "
                                   "still answer")
            if refused:
                receipt["refused"] = choice
                receipt["note"] = (f"{choice!r} is not one of the options this answerer may "
                                   f"take ({', '.join((rec.get('delegate') or {}).get('allow') or [])}); "
                                   f"nothing was applied. " + receipt["note"])
            if person_only:
                receipt["refused"] = choice
                receipt["note"] = (f"{choice!r} is a person's option on this ask "
                                   f"(by: {ir.OPTION_BY_USER}); nothing was applied. "
                                   + receipt["note"])
            return
        if rec.get("gate"):
            # A gate ask is answered by the gate itself: the pick (or the move
            # verdict) is applied under the same rules as a typed answer, and
            # the question closes with it (claunch-vjp4y.2.1).
            job: Dict[str, Any] = {}
            _withdraw(r, rec, f"answered by {handle}: {choice}", skip=(session,))
            _gate_apply(r, rec, choice, by=handle, reason=reason, job=job)
            rec["status"] = "answered"
            rec["closed"] = store_mod.utcnow()
            rec["answer"] = {"decision": choice, "by": handle, "reason": reason,
                             "channel": "responder"}
            if _to_parent_answered(rec, choice, by=handle, reason=reason):
                rec["answer"]["via"] = ASK_TO_PARENT
            r.state["approvals"] = [a for a in r.state.get("approvals") or []
                                    if not (a.get("kind") == "ask"
                                            and a.get("ask") == rec["id"])]
            r.emit("ask_answered", ask=ask_id, node=rec["node"], instance=rec["instance"],
                   decision=choice, by=handle, by_session=session, reason=reason,
                   channel="responder")
            receipt["note"] = ("recorded; the gate is answered and the run continues from "
                               "it")
            if job:
                receipt["verify"] = job
            return
        _withdraw(r, rec, f"answered by {handle}: {choice}", skip=(session,))
        _ask_resolve(r, rec, choice, by=handle, reason=reason, channel="responder")
        receipt["note"] = "decision recorded; the asking session continues from it"
    _mutate(cwd, scope, now, op)
    return receipt


def open_asks(r: Run) -> List[Dict[str, Any]]:
    return [dict(rec) for rec in (r.state.get("asks") or {}).values()
            if rec.get("status") == "open"]


# ---------------------------------------------------------------------------
# collections, node effects ('do:'), triggers, 'wait: until' (doc 2.7, 2.8, 4.5)
#
# State (``state.json``):
#   collections: {name: {kind, items: [...], seq}}   (col_mod owns the shape)
#   cursors:     {address: seq}   -- a log's read position for this run; the
#                address is the collection name for this run's own log and the
#                full address (``side:stack:signals``) for a peer's;
#                ``<key>#<record name>`` is a named consume's position
#   cursor_epochs: {address: epoch} -- the peer log a peer cursor was moved on
#   triggers:    [{id, run, node, label, instance, at, do, round?, push?,
#                 queued_at}] -- ``round`` is :func:`round_of` at queue time; a
#                 record queued by an older process may lack it, and the
#                 performer then reads the run state (claunch-6rjgg)
#   trigger_seq: the last trigger id's number
#   watch_checked: {name: {str(key): epoch}} -- the last watch probe of a record

AT_ENTER = "enter"
AT_LEAVE = "leave"
#: The finish point of ``lifecycle.reset_at``.
RESET_FINISH = "finish"
#: ``wait: until`` read an address whose run is gone (doc 2.7).
OUTCOME_ABSENT = "absent"

PR_DRIVER = "driver"
PR_DAEMON = "daemon"
PR_CHILD = "child"
PR_PEER = "peer"
PR_PERSON = "person"

COLLECTION_OPS = ("push", "set", "remove")
EFFECT_OPS = ("push", "set", "remove", "consume", "run")
#: A ``do:`` ``run`` step's default time limit, and how much of its output a
#: data record keeps (the whole text can be megabytes; the journal keeps the
#: sizes and ``data`` keeps this much -- claunch-s6559).
RUN_TIMEOUT = 60.0
RUN_OUTPUT_LIMIT = 256 * 1024
#: A watch probe's time limit (doc 2.7, watch).
WATCH_TIMEOUT = 30


def _col_specs(r: "Run") -> Dict[str, Dict[str, Any]]:
    return dict((r.chart.meta or {}).get("collections") or {})


def _chart_col_specs(chart: ir.Chart) -> Dict[str, Dict[str, Any]]:
    return dict((chart.meta or {}).get("collections") or {})


def _col_state(r: "Run", name: str) -> Dict[str, Any]:
    specs = _col_specs(r)
    if name not in specs:
        raise col_mod.CollectionError(
            f"no collection {name!r} in this run (declared: {', '.join(specs) or 'none'})")
    cols = r.state.setdefault("collections", {})
    if not isinstance(cols.get(name), dict):
        cols[name] = _new_col(r, specs[name])
    return cols[name]


def _new_col(r: "Run", spec: Dict[str, Any]) -> Dict[str, Any]:
    """An empty collection of this run. ``epoch`` names the run that opened
    the log: a peer's cursor on it (doc 2.9) counts in that log's ``seq`` and
    is void on a log another run opened."""
    cs = col_mod.empty(spec)
    cs["epoch"] = str(r.state.get("run_id") or "")
    return cs


def _self_name(r: "Run", addr: Any) -> str:
    """The collection an effect names: a run writes only its own collections
    (doc 2.9: peers read each other, nobody writes another run's)."""
    target, name = col_mod.parse_address(addr)
    if _peer_scope(r, target) is not None:
        raise col_mod.CollectionError(
            f"collection address {addr!r}: a run writes only its own collections; "
            f"another run's are read (items, fresh, wait until) and consumed")
    _col_state(r, name)
    return name


# -- side runs (doc 2.9): the session's other runs -----------------------------


def _peer_scope(r: "Run", target: str) -> Optional[str]:
    """The slot an address target names, ``None`` for this run itself.
    ``main`` is the session's main run, ``side:<name>`` its side run
    ``name``; ``parent`` is not readable from inside a run (doc 2.8)."""
    if target == "self":
        return None
    if target in col_mod.TRIGGER_TARGETS:
        raise col_mod.CollectionError(f"{target}: addresses are only for triggers")
    own = r.store.scope
    main = store_mod.main_scope(own)
    if target == "main":
        scope = main
    elif target.startswith("side:"):
        try:
            scope = store_mod.side_scope(main, target.split(":", 1)[1])
        except StoreError as exc:
            raise col_mod.CollectionError(str(exc)) from None
    else:
        raise col_mod.CollectionError(f"unknown address target {target!r}")
    return None if scope == own else scope


def _load_peer(cwd: Path, scope: str) -> Optional[Dict[str, Any]]:
    """A peer run read without its lock (state files are replaced whole):
    ``{scope, state, specs, live}``, or None when the slot holds no run."""
    st = RunStore(str(cwd), scope)
    if not st.exists():
        return None
    try:
        state = st.load_state()
        chart = st.load_chart()
    except StoreError:
        return None
    return {"scope": scope, "state": state, "specs": _chart_col_specs(chart), "chart": chart,
            "live": state.get("status") in LIVE_STATUSES}


#: Joins a log's cursor key to a record name: the cursor a named consume
#: moves (``{from, name}``, doc 2.7).
NAME_SEP = "#"


def _cursor_key(own: bool, name: str, addr: str, record: Optional[str] = None) -> str:
    """The ``cursors`` key of a log: the collection name for this run's own
    log, the address for a peer's; ``#<record name>`` for a named cursor."""
    key = name if own else str(addr)
    return f"{key}{NAME_SEP}{record}" if record else key


def _cursor(r: "Run", key: str, cs: Optional[Dict[str, Any]], own: bool) -> int:
    """One cursor (0 when unset). A cursor on a peer's log is void when the
    log is not the one it was moved on (another epoch: a new run that did not
    inherit the log)."""
    cursor = (r.state.get("cursors") or {}).get(key)
    if cursor is None:
        return 0
    if not own and (r.state.get("cursor_epochs") or {}).get(key) != (cs or {}).get("epoch"):
        return 0
    return int(cursor)


def _log_position(r: "Run", addr: str, cs: Optional[Dict[str, Any]], own: bool,
                  record: Optional[str]) -> int:
    """Where this run stands in a log for ``fresh``: its whole-log cursor, or
    -- asking about one record name -- the later of that and the name's own."""
    _target, name = col_mod.parse_address(addr)
    pos = _cursor(r, _cursor_key(own, name, addr), cs, own)
    if record:
        pos = max(pos, _cursor(r, _cursor_key(own, name, addr, record), cs, own))
    return pos


def side_info(cwd: Any, main: str, name: str) -> Dict[str, Any]:
    """What ``side(name)`` reads (doc 2.9): the session's side run ``name``."""
    scope = store_mod.side_scope(main, name)
    peer = _load_peer(Path(str(cwd)), scope)
    if peer is None:
        return {"name": name, "scope": scope, "live": False, "status": None, "run": None,
                "workflow": None}
    st = peer["state"]
    return {"name": name, "scope": scope, "live": peer["live"], "status": st.get("status"),
            "run": st.get("run_id"), "workflow": st.get("workflow")}


#: Journal events that change what a peer reads off this run.
PEER_VISIBLE = ("collection_pushed", "collection_set", "collection_removed",
                "collection_reset", "collection_watch", "done", "aborted")


def _has_peers(r: "Run") -> bool:
    """A main run that declares sides, or a side run."""
    if store_mod.NESTED_SEP in r.store.scope:
        return False
    return bool((r.chart.meta or {}).get("sides")) or bool(store_mod.side_of(r.store.scope))



def peer_scopes(cwd: Any, scope: str) -> List[str]:
    """The other top-level slots of ``scope``'s session in ``cwd``: its main
    run and its side runs."""
    main = store_mod.main_scope(scope)
    out = []
    for other in store_mod.list_scopes(str(cwd)):
        if other == scope or store_mod.NESTED_SEP in other or store_mod.main_scope(other) != main:
            continue
        out.append(other)
    return out


#: how long a poke waits for a peer's lock: a peer that is busy is changing
#: its own state and re-evaluates its waits when it saves (or on the clock's
#: next pass), so the run that poked does not wait for it
POKE_LOCK_TIMEOUT = 0.1


def poke_peers(cwd: str, scope: str, now: Optional[float] = None) -> List[str]:
    """After a run changed what its peers read, re-evaluate the peers'
    ``wait: until`` now instead of on the clock's next pass. Runs after the
    changing run's lock is released; a busy peer is left to the clock."""
    poked = []
    for other in peer_scopes(cwd, scope):
        st = RunStore(cwd, other)
        try:
            state = st.load_state()
        except StoreError:
            continue
        if state.get("status") not in LIVE_STATUSES:
            continue
        if not any((i or {}).get("await") == AW_WAIT for i in (state.get("inst") or {}).values()):
            continue
        try:
            _mutate(cwd, other, now, lambda r: None, lock_timeout=POKE_LOCK_TIMEOUT)
            poked.append(other)
        except (FlowError, StoreError):
            continue
    return poked


def start_side(name: str, *, cwd: Optional[str] = None, main: Optional[str] = None,
               workflow: Optional[str] = None, params: Optional[Dict[str, Any]] = None,
               inputs: Optional[Dict[str, Any]] = None, caps: Any = None,
               force: bool = False, now: Optional[float] = None,
               driver: Optional[str] = None, caller: str = CALLER_USER) -> Dict[str, Any]:
    """Start the side run ``name`` of the session whose main run is in slot
    ``main`` (doc 2.9): the main run must be live and declare it under
    ``sides:``; the side runs that definition in slot ``<main>+<name>``,
    driven by the main run's driver."""
    main = store_mod.normalize_scope(main)
    if store_mod.side_of(main) or store_mod.NESTED_SEP in main:
        raise FlowError(f"slot {main!r} is not a session's main run; a side run is started "
                        f"beside the main run")
    mst = RunStore(cwd, main)
    if not mst.exists():
        raise FlowError(f"no cflow2 run in slot {main!r}: a side run starts beside a live "
                        f"main run that declares it (sides:)")
    mstate = mst.load_state()
    mchart = mst.load_chart()
    if mstate.get("status") not in LIVE_STATUSES:
        raise FlowError(f"the main run ({mstate.get('workflow')}) is {mstate.get('status')}; "
                        f"side runs start only beside a live main run")
    sides = (mchart.meta or {}).get("sides") or {}
    if name not in sides:
        raise FlowError(f"{mchart.name} declares no side run {name!r} "
                        f"(sides: {', '.join(sides) or 'none'})")
    if workflow and str(workflow) != str(sides[name]):
        raise FlowError(f"side run {name!r} runs {sides[name]}, as {mchart.name} declares; "
                        f"got {workflow!r}")
    chart = load_definition(str(sides[name]), str(mst.cwd))
    who = driver_of(mstate) if driver is None else str(driver or "")
    return start(chart, cwd=str(mst.cwd), scope=store_mod.side_scope(main, name),
                 params=params, caps=caps, force=force, now=now, driver=who, caller=caller,
                 inputs=inputs, side={"name": name, "main": main,
                                      "main_run": mstate.get("run_id")},
                 # the side run belongs to the same session, so its person
                 # gates are the same parent's to answer
                 driver_parent=driver_parent_of(mstate))


def abort_sides(session: str, cwd: str, reason: str,
                now: Optional[float] = None) -> List[str]:
    """Abort every live side run of ``session`` in ``cwd`` (the daemon, when
    the session ended: doc 2.9). Returns the slots aborted."""
    out = []
    if not str(session or "").strip():
        return out
    try:
        main = store_mod.main_scope(store_mod.normalize_scope(str(session)))
    except StoreError:
        return out
    for scope in peer_scopes(cwd, main):
        if not store_mod.side_of(scope):
            continue
        try:
            state = RunStore(cwd, scope).load_state()
        except StoreError:
            continue
        if state.get("status") not in LIVE_STATUSES:
            continue
        try:
            abort(reason, cwd=cwd, scope=scope, now=now)
            out.append(scope)
        except (FlowError, StoreError):
            continue
    return out


class _ColResolver:
    """What :mod:`.expr` reads collections through (``items``, ``count``,
    ``fresh``, ``exists``, ``side``). ``strict`` (guards, effects): a
    collection a live peer does not declare is an error; a missing or
    finished peer reads as what it holds (nothing when there is no run).
    Not strict (``wait: until``): every such address is noted in ``absent``
    -- the wait ends ``absent`` unless the expression holds anyway."""

    def __init__(self, r: "Run", strict: bool = True) -> None:
        self.r = r
        self.strict = strict
        self.absent: List[str] = []
        self._peers: Dict[str, Optional[Dict[str, Any]]] = {}

    def _miss(self, addr: str) -> None:
        if addr not in self.absent:
            self.absent.append(addr)

    def _peer(self, scope: str) -> Optional[Dict[str, Any]]:
        if scope not in self._peers:
            self._peers[scope] = _load_peer(self.r.store.cwd, scope)
        return self._peers[scope]

    def _col(self, addr: str) -> Tuple[Optional[Dict[str, Any]], bool]:
        """``(col_state, own)`` the address reads; ``(None, False)`` for a peer
        that holds nothing to read."""
        try:
            target, name = col_mod.parse_address(addr)
            if target in col_mod.TRIGGER_TARGETS and not self.strict:
                self._miss(addr)  # trigger-only (check refuses it); absent here
                return None, False
            scope = _peer_scope(self.r, target)
        except col_mod.CollectionError as exc:
            raise expr_mod.ExprError(str(exc)) from None
        if scope is None:
            specs = _col_specs(self.r)
            if name not in specs:
                raise expr_mod.ExprError(
                    f"no collection {name!r} in this run (declared: "
                    f"{', '.join(specs) or 'none'})")
            return (self.r.state.get("collections") or {}).get(name), True
        peer = self._peer(scope)
        if peer is None:
            self._miss(addr)
            return None, False
        if name not in peer["specs"]:
            if self.strict and peer["live"]:
                raise expr_mod.ExprError(
                    f"{addr!r}: the run in slot {scope!r} ({peer['state'].get('workflow')}) "
                    f"declares no collection {name!r}")
            self._miss(addr)
            return None, False
        if not peer["live"]:
            self._miss(addr)
        return (peer["state"].get("collections") or {}).get(name), False

    def items(self, addr: str, status: Optional[str] = None) -> List[Dict[str, Any]]:
        cs, _own = self._col(addr)
        return col_mod.items(cs, status)

    def fresh(self, addr: str, field: Optional[str] = None) -> bool:
        cs, own = self._col(addr)
        return col_mod.fresh(cs, _log_position(self.r, addr, cs, own, field), field)

    def exists(self, addr: str) -> bool:
        try:
            target, name = col_mod.parse_address(addr)
            scope = _peer_scope(self.r, target)
        except col_mod.CollectionError:
            return False
        if scope is None:
            return name in _col_specs(self.r)
        peer = self._peer(scope)
        return bool(peer and peer["live"] and name in peer["specs"])

    def side(self, name: str) -> Dict[str, Any]:
        try:
            return side_info(self.r.store.cwd, store_mod.main_scope(self.r.store.scope), name)
        except StoreError as exc:
            raise expr_mod.ExprError(str(exc)) from None


def _init_collections(r: "Run", previous: Optional[Dict[str, Any]]) -> None:
    """A new run's collections: empty, or -- ``lifecycle.inherit`` -- the
    previous run's in this slot (same workflow name), cleaned up, with this
    run's cursors on them. Cursors on peers' logs (doc 2.9) carry over with
    their epochs: they are this slot's place in another run's log."""
    old_cursors = (previous or {}).get("cursors") or {}
    old_epochs = (previous or {}).get("cursor_epochs") or {}
    for key in [k for k in old_cursors if ":" in str(k) and k in old_epochs]:
        r.state.setdefault("cursors", {})[key] = old_cursors[key]
        r.state.setdefault("cursor_epochs", {})[key] = old_epochs[key]
    specs = _col_specs(r)
    if not specs:
        return
    cols = r.state.setdefault("collections", {})
    cursors = r.state.setdefault("cursors", {})
    old_cols = (previous or {}).get("collections") or {}
    for name, spec in specs.items():
        if previous is not None and spec["lifecycle"].get("inherit"):
            cols[name], summary = col_mod.inherit_report(old_cols.get(name), spec, r.now)
            if not summary.get("inherited"):
                cols[name] = _new_col(r, spec)
            else:
                # an inherited log keeps its epoch: peers' cursors stay valid
                cols[name]["epoch"] = ((old_cols.get(name) or {}).get("epoch")
                                       or str(previous.get("run_id") or ""))
                for key in old_cursors:
                    if key == name or str(key).startswith(name + NAME_SEP):
                        cursors[key] = old_cursors[key]
                ev = dict(summary)
                ev.pop("event", None)
                r.emit("collection_inherited", run_from=previous.get("run_id"),
                       cursor=cursors.get(name), **ev)
                if name == "landing":
                    from . import landing_receipts
                    landing_receipts.inherit(r, previous)
            continue
        cols[name] = _new_col(r, spec)
    r.state.setdefault("triggers", [])


def _col_apply(r: "Run", op: str, name: str, *, principal: str, by: str, key: Any = None,
               item: Any = None, fields: Any = None, tid: Optional[str] = None) -> Dict[str, Any]:
    """One push/set/remove on this run's collection ``name`` (journaled);
    :class:`.collections.CollectionError` when refused."""
    cs = _col_state(r, name)
    spec = _col_specs(r)[name]
    if op == "push":
        ev = col_mod.apply_push(cs, spec, item, principal=principal, by=by, now=r.now, tid=tid)
    elif op == "set":
        ev = col_mod.apply_set(cs, spec, key, fields, principal=principal, by=by, now=r.now)
    elif op == "remove":
        ev = col_mod.apply_remove(cs, spec, key, principal=principal, by=by, now=r.now)
    else:
        raise col_mod.CollectionError(f"unknown collection operation {op!r} "
                                      f"(push, set, remove)")
    ev = dict(ev)
    if name == "landing" and op == "push":
        from . import landing_receipts
        r.state["landing_receipt_target"] = (spec.get("env") or {}).get("TARGET")
        landing_receipts.observe_push(r, ev, by, tid)
    r.emit(str(ev.pop("event")), **ev)
    return ev


def _consume(r: "Run", addr: Any, by: str, record: Optional[str] = None) -> None:
    """Move this run's cursor to the end of a log -- its own, or a peer's
    (the cursor is this run's, so nothing is written to the peer). With
    ``record``, only the cursor for records of that name moves: the log's
    other names stay fresh."""
    if isinstance(addr, dict):
        addr, record = addr.get("addr"), addr.get("name") or record
    target, name = col_mod.parse_address(addr)
    scope = _peer_scope(r, target)
    key = _cursor_key(scope is None, name, str(addr), record)
    if scope is None:
        cs = _col_state(r, name)
        epoch = None
    else:
        peer = _load_peer(r.store.cwd, scope)
        if peer is None or name not in peer["specs"]:
            raise col_mod.CollectionError(
                f"consume {addr!r}: no run in slot {scope!r} declares {name!r}")
        cs = (peer["state"].get("collections") or {}).get(name) or col_mod.empty(
            peer["specs"][name])
        epoch = cs.get("epoch")
    if cs.get("kind") != "log":
        raise col_mod.CollectionError(f"consume {addr!r}: only a log has a cursor")
    cursors = r.state.setdefault("cursors", {})
    before = cursors.get(key)
    cursors[key] = col_mod.end_cursor(cs)
    if scope is not None:
        r.state.setdefault("cursor_epochs", {})[key] = epoch
    r.emit("cursor_moved", address=key, before=before, after=cursors[key], by=by)


# -- node effects ('do:') ------------------------------------------------------------


def _effect_parts(raw: Any) -> Tuple[str, Any, str, Any]:
    """``(op, body, at, when)`` of one ``do:`` entry. The compiled shape is
    flat (``{op, addr, at, when, item | key, fields}``, frontend
    ``_do_list``); the surface form ``{push: {to, item}, at?, when?}``
    (``{consume: ADDR}``) is read as well."""
    if not isinstance(raw, dict):
        raise col_mod.CollectionError(f"a do: entry must be a mapping, got {raw!r}")
    op = raw.get("op")
    if op is None:
        found = [k for k in EFFECT_OPS if k in raw]
        if len(found) != 1:
            raise col_mod.CollectionError(
                f"a do: entry names one of {', '.join(EFFECT_OPS)}: {raw!r}")
        op = found[0]
    body = raw[op] if op in raw else raw
    return str(op), body, str(raw.get("at") or AT_LEAVE), raw.get("when")


def _effect_value(r: "Run", iid: Optional[str], value: Any, env: Dict[str, Any]) -> Any:
    """A field value of an effect: an expression (doc 2.7: string constants
    are quoted), or the compiler's ``{expr}``/``{lit}`` wrapping."""
    if isinstance(value, dict) and "expr" in value and len(value) == 1:
        return expr_mod.evaluate(value["expr"], env)
    if isinstance(value, dict) and "lit" in value and len(value) == 1:
        return value["lit"]
    if isinstance(value, str):
        return expr_mod.evaluate(value, env)
    return value


def _effect_env(r: "Run", iid: str, outcome: Optional[str]) -> Dict[str, Any]:
    env = r.env(iid)
    if outcome is not None:
        env["outcome"] = outcome
    return env


def _run_effect(r: "Run", iid: str, node: ir.Node, body: Dict[str, Any],
                env: Dict[str, Any]) -> None:
    """One ``do:`` ``run`` step (claunch-s6559): run ``cmd``, bind
    ``{code, stdout, stderr, value, selected}`` at ``into`` in ``data``,
    journal ``do_run``, and raise :class:`CollectionError` for what the design
    keeps explicit -- a non-zero code outside ``allow_exit``, a parse or
    select that does not hold, a timeout. Nothing fails silently: a failed run
    still lands its record in ``data`` so the reason can be read afterwards."""
    argv = [str(_effect_value(r, iid, raw, env)) for raw in (body.get("cmd") or [])]
    if not argv:
        raise col_mod.CollectionError("run: 'cmd' is empty")
    into = str(body.get("into") or "")
    if not into:
        raise col_mod.CollectionError("run: needs 'into'")
    timeout = float(body.get("timeout") or RUN_TIMEOUT)
    full_env = engine_env(str(r.store.cwd))
    full_env.update(_value_env(r, iid))
    # The daemon's interpreter configuration stays with the daemon, the rule
    # :func:`verify_env` applies above: a free-threading build runs with
    # ``PYTHON_GIL=0``, and a plain (GIL) CPython refuses it during preinit --
    # before any of the child's code runs -- so the engine node died instead
    # of answering and the chain moved on without it (claunch-q60zb:
    # landing-target-now lost its landing request that way; claunch-t9xko and
    # claunch-v3d4i are the same leak at the session and verify seams).
    from ..daemon import instance_manifest

    for _var in instance_manifest.INTERPRETER_ONLY_ENV:
        full_env.pop(_var, None)
    started = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(argv, cwd=str(r.store.cwd), capture_output=True,
                              timeout=timeout, env=full_env)
        code, out, err = proc.returncode, proc.stdout or b"", proc.stderr or b""
    except subprocess.TimeoutExpired as exc:
        timed_out, code = True, None
        out, err = exc.stdout or b"", exc.stderr or b""
    except OSError as exc:
        raise col_mod.CollectionError(f"run: cannot execute {argv[0]!r}: {exc}") from None
    seconds = round(time.monotonic() - started, 3)
    stdout, stderr = _run_text(out), _run_text(err)
    record: Dict[str, Any] = {"code": code, "stdout": stdout, "stderr": stderr}
    if max(len(stdout), len(stderr)) >= RUN_OUTPUT_LIMIT:
        record["truncated"] = True
    parse = body.get("parse")
    failure: Optional[str] = None
    selected = None
    if timed_out:
        failure = f"run: timeout after {timeout:g}s"
    if failure is None and parse:
        try:
            value = _run_parse(parse, stdout)
        except ValueError as exc:
            failure = f"run: parse({parse}): {exc}: {stdout[:200]!r}"
        else:
            record["value"] = value
    if failure is None and body.get("select") is not None:
        spec = body["select"] if isinstance(body["select"], dict) else {"path": body["select"]}
        path = str(spec.get("path") or "")
        try:
            selected = _run_pick(record.get("value"), path)
        except KeyError:
            if spec.get("default") is None:
                failure = f"run: select: no key {path!r} in the parsed value"
            else:
                selected = _effect_value(r, iid, spec["default"], env)
        if failure is None:
            record["selected"] = selected
    allowed = body.get("allow_exit")
    if failure is None and code not in (allowed if allowed is not None else [0]):
        first = (stderr.strip().splitlines() or [""])[0]
        failure = f"run: exit {code}: {first[:200]}"
    _data_write(r, into, record)
    r.emit("do_run", node=node.label or node.id, argv=argv, code=code, seconds=seconds,
           stdout_bytes=len(out), stderr_bytes=len(err), into=into, parse=parse,
           selected=selected, timed_out=True if timed_out else None)
    if failure:
        raise col_mod.CollectionError(failure)


def _run_text(raw: Any) -> str:
    """Command output as text, cut at :data:`RUN_OUTPUT_LIMIT` characters."""
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", "replace")
    else:
        text = str(raw or "")
    return text[:RUN_OUTPUT_LIMIT]


def _run_parse(parse: str, stdout: str) -> Any:
    """``parse: json`` -> the decoded value; ``parse: line`` -> the first line
    (stripped). A JSON parse failure raises ``ValueError`` (the caller turns
    it into the step's failure)."""
    if parse == "json":
        try:
            return json.loads(stdout)
        except ValueError as exc:
            raise ValueError(str(exc)) from None
    lines = stdout.strip().splitlines()
    return lines[0].strip() if lines else ""


def _run_pick(value: Any, path: str) -> Any:
    """Walk ``path`` (``a.b.0``) through dicts and lists; ``KeyError`` when a
    segment is absent or the value is the wrong shape."""
    cur = value
    for seg in [p for p in path.split(".") if p]:
        if isinstance(cur, dict) and seg in cur:
            cur = cur[seg]
        elif isinstance(cur, list) and seg.lstrip("-").isdigit() and -len(cur) <= int(seg) < len(cur):
            cur = cur[int(seg)]
        else:
            raise KeyError(seg)
    return cur


def _data_write(r: "Run", path: str, value: Any) -> None:
    """Write ``value`` at the dotted ``path`` of this run's ``data`` (making
    the parents), so ``flow_status`` and ``${data...}`` read it back."""
    data = r.state.setdefault("data", {})
    parts = [p for p in str(path).split(".") if p]
    cur: Dict[str, Any] = data
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def _apply_effects(r: "Run", iid: str, node: ir.Node, at: str,
                   outcome: Optional[str] = None) -> Optional[str]:
    """Apply the node's ``do:`` entries for ``at``, all or nothing; the
    reason when one fails (refused access, a bad field, an expression
    error), ``None`` otherwise. The principal is the driver."""
    entries = node.get("do") or []
    if not entries or not isinstance(entries, list):
        return None
    saved = (copy.deepcopy(r.state.get("collections")), copy.deepcopy(r.state.get("cursors")))
    mark = len(r.events)
    by = driver_of(r.state) or PR_DRIVER
    try:
        for raw in entries:
            op, body, when_at, when = _effect_parts(raw)
            if when_at != at:
                continue
            env = _effect_env(r, iid, outcome if at == AT_LEAVE else None)
            if when is not None and not expr_mod.truthy(_effect_value(r, iid, when, env)):
                continue
            if op == "consume":
                addrs = body.get("addr") if isinstance(body, dict) else body
                record = body.get("name") if isinstance(body, dict) else None
                for addr in (addrs if isinstance(addrs, list) else [addrs]):
                    _consume(r, addr, by, record)
                continue
            if op == "run":
                if not isinstance(body, dict):
                    raise col_mod.CollectionError(f"run: needs a mapping, got {body!r}")
                _run_effect(r, iid, node, body, env)
                continue
            if not isinstance(body, dict):
                raise col_mod.CollectionError(f"{op}: needs a mapping, got {body!r}")
            addr = body.get("addr") or (body.get("to") if op == "push" else body.get("in"))
            name = _self_name(r, addr)
            if op == "push":
                raw_item = body.get("item")
                if not isinstance(raw_item, dict):
                    raise col_mod.CollectionError(f"push to {addr!r}: 'item' must be a mapping")
                item = {k: _effect_value(r, iid, v, env) for k, v in raw_item.items()}
                _col_apply(r, "push", name, principal=PR_DRIVER, by=by, item=item)
                continue
            key = _effect_value(r, iid, body.get("key"), env)
            if op == "set":
                raw_fields = body.get("fields")
                if not isinstance(raw_fields, dict):
                    raise col_mod.CollectionError(f"set in {addr!r}: 'fields' must be a mapping")
                fields = {k: _effect_value(r, iid, v, env) for k, v in raw_fields.items()}
                _col_apply(r, "set", name, principal=PR_DRIVER, by=by, key=key, fields=fields)
            else:
                _col_apply(r, "remove", name, principal=PR_DRIVER, by=by, key=key)
    except (col_mod.CollectionError, expr_mod.ExprError) as exc:
        r.state["collections"], r.state["cursors"] = saved
        del r.events[mark:]
        return f"do ({at}) on {node.label or node.id}: {exc}"
    return None


def _leave_effects(r: "Run", iid: str, node: ir.Node, outcome: str,
                   value: Any) -> Tuple[str, Any]:
    """``do`` at leave; a failing effect turns the outcome to ``fail``."""
    err = _apply_effects(r, iid, node, AT_LEAVE, outcome)
    if not err:
        return outcome, value
    value = {"reason": err, "original": {"outcome": outcome, "value": value}}
    r.state.setdefault("result", {})[node_key(node)] = {"outcome": ir.OUTCOME_FAIL,
                                                        "value": value}
    return ir.OUTCOME_FAIL, value


# -- triggers --------------------------------------------------------------------------


def _trigger_parts(raw: Any) -> Tuple[Optional[str], str, Optional[Dict[str, Any]]]:
    """``(do, at, push)``: ``briefing`` (at enter), ``{do, at}``, ``{at, push}``."""
    if isinstance(raw, str):
        return raw, AT_ENTER, None
    if not isinstance(raw, dict):
        return None, AT_ENTER, None
    push = raw.get("push") if isinstance(raw.get("push"), dict) else None
    do = raw.get("do") or ("push" if push is not None else None)
    return (str(do) if do else None), str(raw.get("at") or AT_ENTER), push


def _push_data_keys(push: Dict[str, Any]) -> List[str]:
    """The top-level ``$data`` keys a trigger push's ``each``/``item``
    expressions read (doc 2.8), sorted; an expression that does not parse
    contributes none (the daemon reports it when it evaluates)."""
    keys: Set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for sub in node:
                walk(sub)
            return
        if not isinstance(node, tuple) or not node:
            return
        if node[0] == "ref":
            if node[1] == "data" and node[2] and node[2][0][0] == "field":
                keys.add(str(node[2][0][1]))
            for seg in node[2]:
                if seg[0] == "index":
                    walk(seg[1])
            return
        for item in node[1:]:
            walk(item)

    texts = [push.get("each")] + list((push.get("item") or {}).values())
    for text in texts:
        if isinstance(text, str):
            try:
                walk(expr_mod.parse(text).ast)
            except expr_mod.ExprError:
                continue
    return sorted(keys)


#: State key: how many nudges (the agent's queued ``landing-nudge`` reports and
#: the daemon's reminders, trigger ``landing-nudge``) each
#: landing request has had, by its ``landing_request.trigger_id``
#: (claunch-az237.16).
LANDING_NUDGES = "landing_nudges"

#: The agent task that sends a landing request's nudges itself
#: (improv-worker-v2 ``landing-nudge``).
LANDING_NUDGE_LABEL = "landing-nudge"


def _count_agent_landing_nudge(r: "Run", node: ir.Node, outcome: str, value: Any) -> None:
    """The agent's own ``landing-nudge`` task reported a nudge that reached the
    request's queue (``route: queued``): count it in :data:`LANDING_NUDGES`
    under the same request, so the daemon's next reminder numbers itself
    after it -- the first daemon reminder is the 2nd nudge of that request,
    not the 1st (claunch-az237.16.2). Called once per completion of the
    instance; a repeated report of the same instance is refused before it
    gets here, so nothing is counted twice."""
    if (node.label or "") != LANDING_NUDGE_LABEL or outcome != ir.OUTCOME_OK:
        return
    if not isinstance(value, dict) or value.get("route") != "queued":
        return
    req = r.state.get("landing_request") or {}
    key = str(req.get("trigger_id") or "")
    nudges = r.state.setdefault(LANDING_NUDGES, {})
    nudges[key] = int(nudges.get(key) or 0) + 1


def _queue_triggers(r: "Run", iid: str, node: ir.Node, at: str,
                    outcome: Optional[str] = None) -> None:
    """Record the node's triggers for ``at`` (``trigger_queued``); the daemon
    clock claims and performs them (doc 2.8). Every pass records again. A
    trigger whose ``when`` is false now is not recorded (``trigger_not_queued``
    says so); one whose ``when``
    cannot be evaluated is not recorded either (``trigger_skipped`` says why
    -- a trigger never holds the run)."""
    for raw in node.get("triggers") or []:
        do, when_at, push = _trigger_parts(raw)
        if not do or when_at != at:
            continue
        when = raw.get("when") if isinstance(raw, dict) else None
        if when is not None:
            try:
                ok = expr_mod.truthy(_effect_value(
                    r, iid, when, _effect_env(r, iid, outcome if at == AT_LEAVE else None)))
            except expr_mod.ExprError as exc:
                r.emit("trigger_skipped", node=node.id, label=node.label or None,
                       instance=iid, at=at, do=do, reason=f"when ({when}): {exc}")
                continue
            if not ok:
                r.emit("trigger_not_queued", node=node.id, label=node.label or None,
                       instance=iid, at=at, do=do, reason=f"when ({when}) is false")
                continue
        r.state["trigger_seq"] = int(r.state.get("trigger_seq") or 0) + 1
        tid = f"t{r.state['trigger_seq']}"
        rec: Dict[str, Any] = {"id": tid, "run": str(r.state.get("run_id") or ""),
                               "node": node.id, "label": node.label or None,
                               "instance": iid, "at": at, "do": do,
                               "round": _trigger_round(r),
                               "queued_at": store_mod.utcnow()}
        if do == "landing-nudge":
            # what the daemon's reminder says, as the run stands now
            # (claunch-az237.16): who the request went to, the frozen tip,
            # and how many reminders this request has had before this one
            req = r.state.get("landing_request") or {}
            nudges = r.state.setdefault(LANDING_NUDGES, {})
            key = str(req.get("trigger_id") or "")
            nudges[key] = int(nudges.get(key) or 0) + 1
            rec["landing"] = {"request": copy.deepcopy(req), "nudge": nudges[key],
                              "mesh": r.state.get("mesh"),
                              "issue": ((r.state.get("data") or {}).get("claim") or {}).get("issue")
                              or ((r.state.get("data") or {}).get("inputs") or {}).get("issue")}
        if push is not None:
            rec["push"] = copy.deepcopy(push)
            # $data.<key> in a push expression reads the run's data as it is
            # now, at the node change -- the daemon performs it later, from a
            # record that must not depend on what the run did meanwhile.
            keys = _push_data_keys(push)
            if keys:
                data = r.state.get("data") or {}
                rec["data"] = {k: copy.deepcopy(data.get(k)) for k in keys}
        r.state.setdefault("triggers", []).append(rec)
        if do == "enqueue-landing" or str((push or {}).get("to") or "") in ("parent:landing", "leader:landing"):
            r.state["landing_request_trigger"] = f"{rec['run']}/{tid}"
        r.emit("trigger_queued", trigger=tid, node=node.id, label=node.label or None,
               instance=iid, at=at, do=do)


def _trigger_round(r: "Run") -> Optional[int]:
    """The round a trigger is recorded in (:func:`round_of`: the iteration of
    the ``rounds: true`` loop, or a recurring slot's round, else
    ``state.round``). ``plan-round`` opens the driver's plan of this round
    (claunch-r3j1o.1); the value is taken now, as the record is performed
    later."""
    return round_of(r.state, r.chart)


#: A claim older than this many seconds is released and handed out again
#: (2x the daemon's per-trigger limit, ``cflow2_triggers.ACTION_TIMEOUT``).
TRIGGER_CLAIM_STALE = 240.0


def claim_triggers(cwd: Optional[str] = None, scope: Optional[str] = None, *,
                   boot: str = "", now: Optional[float] = None,
                   stale_after: float = TRIGGER_CLAIM_STALE,
                   held: Any = ()) -> List[Dict[str, Any]]:
    """Hand out the recorded triggers that are not claimed yet, marking each
    in ``state.triggers`` with ``claimed_at`` and ``claim_boot`` (the record
    stays until :func:`complete_trigger`: at least once, doc 2.8). A claim
    made by another daemon boot, or older than ``stale_after`` seconds, is
    released first (``trigger_requeued``) and handed out again -- unless its
    id is in ``held`` (the caller still has it in hand). A run in
    any status is claimable -- the last node's leave triggers are recorded
    as the run finishes."""
    st = RunStore(cwd, scope)
    if not st.exists():
        return []
    clock_now = time.time() if now is None else float(now)
    boot = str(boot or "")
    held = {str(h) for h in held or ()}
    with st.lock():
        try:
            state = st.load_state()
        except StoreError:
            return []
        recs = state.get("triggers") or []
        if not recs:
            return []
        if any(a.get("monitor") == "storage-recovery" for a in state.get("approvals", [])):
            return []
        events: List[Dict[str, Any]] = []
        taken: List[Dict[str, Any]] = []
        for rec in recs:
            if rec.get("claimed_at") is not None:
                if str(rec.get("id") or "") in held:
                    continue
                why = None
                if str(rec.get("claim_boot") or "") != boot:
                    why = "the daemon restarted before this trigger completed"
                elif clock_now - float(rec.get("claimed_at") or 0) > stale_after:
                    why = f"the claim is older than {stale_after:g}s"
                if why is None:
                    continue
                events.append({"ts": store_mod.utcnow(), "event": "trigger_requeued",
                               "trigger": rec.get("id"), "reason": why})
            rec["claimed_at"] = clock_now
            rec["claim_boot"] = boot
            taken.append(copy.deepcopy(rec))
        if not taken:
            return []
        st.commit(state, events)
    return taken


def defer_trigger(cwd: Optional[str], scope: Optional[str], tid: str, *, attempt: int,
                  limit: int, interval: float, reason: Any) -> bool:
    """Journal ``trigger_deferred``: a claimed trigger named a failure a later
    pass can measure differently -- a landing request whose receiver's queue
    is declared and not live (between rounds, or not restored yet), or an
    input the trigger could not read (the issue board another writer held,
    claunch-bog3f) -- and the clock will perform it again in ``interval``
    seconds. The record stays in ``state.triggers`` (still claimed);
    :func:`complete_trigger` ends it when a later attempt is performed or the
    last one is skipped (claunch-5dvvn, claunch-az237.6). False when the slot
    holds no run."""
    st = RunStore(cwd, scope)
    if not st.exists():
        return False
    ev: Dict[str, Any] = {"ts": store_mod.utcnow(), "event": "trigger_deferred",
                          "trigger": tid, "attempt": int(attempt), "limit": int(limit),
                          "interval": float(interval), "reason": str(reason)}
    with st.lock():
        try:
            state = st.load_state()
        except StoreError:
            return False
        if state is None:
            return False
        st.commit(state, [ev])
    return True


def complete_trigger(cwd: Optional[str], scope: Optional[str], tid: str, performed: bool,
                     detail: Any = None) -> bool:
    """End a claimed trigger: remove its record from ``state.triggers`` and
    journal ``trigger_done`` (``detail``) or ``trigger_skipped``
    (``reason``). False when the slot holds no run."""
    st = RunStore(cwd, scope)
    if not st.exists():
        return False
    ev: Dict[str, Any] = {"ts": store_mod.utcnow(),
                          "event": "trigger_done" if performed else "trigger_skipped",
                          "trigger": tid}
    if detail is not None:
        ev["detail" if performed else "reason"] = detail
    with st.lock():
        try:
            state = st.load_state()
        except StoreError:
            return False
        if state is not None:
            recs = state.get("triggers") or []
            failed = next((rec for rec in recs if str(rec.get("id") or "") == str(tid)), None)
            if not performed and failed and (failed.get("run") == state.get("run_id")):
                to = str((failed.get("push") or {}).get("to") or "")
                trigger_id = f"{state['run_id']}/{tid}"
                latest = state.get("landing_request_trigger")
                if (not latest or latest == trigger_id) and (failed.get("do") == "enqueue-landing" or
                                                            to in ("parent:landing", "leader:landing")):
                    state["landing_request"] = {
                        "trigger_id": trigger_id,
                        "worker_run": state["run_id"], "worker_round": failed.get("round"),
                        "failure": str(detail or "landing request was not queued"),
                    }
            kept = [rec for rec in recs if str(rec.get("id") or "") != str(tid)]
            if len(kept) != len(recs):
                state["triggers"] = kept
        st.commit(state, [ev])
    return True


# -- lifecycle.reset_at ----------------------------------------------------------------


def _reset_at(r: "Run", node: Optional[ir.Node]) -> None:
    """Clean up the collections whose ``reset_at`` names ``node`` (its id or
    label), or ``finish`` when ``node`` is None (the run ended, any status)."""
    specs = _col_specs(r)
    if not specs:
        return
    names = (RESET_FINISH,) if node is None else tuple(x for x in (node.id, node.label) if x)
    for name, spec in specs.items():
        points = spec.get("lifecycle", {}).get("reset_at") or []
        hit = next((p for p in names if p in points), None)
        if hit is None:
            continue
        summary = dict(col_mod.reset(_col_state(r, name), spec, r.now))
        summary.pop("event", None)
        r.emit("collection_reset", at=hit, **summary)


# -- wait: until ------------------------------------------------------------------------


def _until_step(r: "Run", iid: str, node: ir.Node) -> bool:
    """Evaluate a ``wait: until`` instance: ``ok`` (and consume) when the
    expression holds, ``absent`` when it read another run that is not there,
    ``timeout`` past ``seconds``; an expression error fails it. True when
    the wait finished."""
    resolver = _ColResolver(r, strict=False)
    env = r.env(iid)
    env[expr_mod.COLLECTIONS_KEY] = resolver
    try:
        held = expr_mod.truthy(expr_mod.evaluate(node.get("until"), env))
    except expr_mod.ExprError as exc:
        _complete(r, iid, ir.OUTCOME_FAIL, {"reason": f"until: {exc}"})
        return True
    if not held and resolver.absent:
        _complete(r, iid, OUTCOME_ABSENT, {"absent": resolver.absent})
        return True
    if held:
        by = driver_of(r.state) or PR_DRIVER
        try:
            for addr in node.get("consume") or []:
                _consume(r, addr, by)
        except col_mod.CollectionError as exc:
            _complete(r, iid, ir.OUTCOME_FAIL, {"reason": f"consume: {exc}"})
            return True
        _complete(r, iid, ir.OUTCOME_OK, {"until": node.get("until")})
        return True
    due = r.inst[iid]["frame"].get("due")
    if due is not None and r.now >= due:
        _complete(r, iid, ir.OUTCOME_TIMEOUT, {"seconds": _frame_seconds(r, iid, node)})
        return True
    return False


def _tick_until(r: "Run") -> int:
    """Re-evaluate every ``wait: until`` after a change to the run."""
    if _halted(r):
        return 0
    moved = 0
    for _ in range(100):
        fired = False
        for iid in sorted(r.inst, key=lambda k: int(k.rsplit("@", 1)[1])):
            inst = r.inst.get(iid)
            if not inst or inst.get("await") != AW_WAIT:
                continue
            node = r.chart.node(inst["node"])
            if node.get("until") is not None and _until_step(r, iid, node):
                fired = True
                break
        if not fired:
            break
        moved += 1
    return moved


# -- external operations (daemon, MCP, CLI) ---------------------------------------------


def _col_summary(r: "Run") -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    cols = r.state.get("collections") or {}
    cursors = r.state.get("cursors") or {}
    for name, spec in _col_specs(r).items():
        cs = cols.get(name) or col_mod.empty(spec)
        recs = col_mod.items(cs)
        entry: Dict[str, Any] = {"kind": spec["kind"], "count": len(recs), "seq": cs.get("seq", 0),
                                 "items": recs}
        if spec.get("key"):
            entry["key"] = spec["key"]
        if spec.get("status"):
            counts: Dict[str, int] = {}
            for rec in recs:
                counts[str(rec.get("status"))] = counts.get(str(rec.get("status")), 0) + 1
            entry["statuses"] = counts
            if spec["status"].get("settled"):
                # claunch-trh9f.11: the MCP brief leaves settled records out
                entry["settled"] = list(spec["status"]["settled"])
        if spec["kind"] == "log":
            entry["cursor"] = cursors.get(name)
            entry["fresh"] = sum(1 for rec in recs
                                 if int(rec.get("seq") or 0) > int(cursors.get(name) or 0))
        out[name] = entry
    return out


def collection_view(cwd: Optional[str] = None, scope: Optional[str] = None) -> Dict[str, Any]:
    """The run's collections (records, counts, cursors) and how many
    triggers wait for the daemon -- for the web UI, MCP and status."""
    st = RunStore(cwd, scope)
    if not st.exists():
        return {"status": "idle", "scope": st.scope, "cwd": str(st.cwd), "collections": {},
                "pending_triggers": 0}
    r = Run.load(st)
    from . import landing_receipts
    return {"run": r.state.get("run_id"), "workflow": r.state.get("workflow"),
            "status": r.status, "scope": st.scope, "cwd": str(st.cwd),
            "driver": driver_of(r.state) or None, "collections": _col_summary(r),
            "pending_triggers": len(r.state.get("triggers") or []),
            "landing_receipts": landing_receipts.views(r.state)}


def landing_ack(*, cwd: Optional[str] = None, scope: Optional[str] = None,
                session: str = "", principal: str = PR_DRIVER,
                updates: Any = None, owner_run: str = "",
                now: Optional[float] = None) -> Dict[str, Any]:
    """List or atomically update the driver's landing plans. Never sets landed."""
    from . import landing_receipts

    def fn(r: Run) -> Dict[str, Any]:
        _require_live(r)
        if principal not in (PR_DRIVER, "person") or (principal == PR_DRIVER and not may_drive(r.state, session)):
            raise FlowError("only the landing owner driver or a person may acknowledge requests")
        if "landing" not in _col_specs(r):
            raise FlowError("this run has no landing collection")
        if updates is not None:
            try:
                landing_receipts.apply_ack(r, updates, owner_run)
            except ValueError as exc:
                raise FlowError(str(exc)) from None
        return {"owner_run": r.state["run_id"], "scope": r.store.scope,
                "landing_receipts": landing_receipts.views(r.state)}

    if updates is None:
        r = Run.load(RunStore(cwd, scope), now)
        return fn(r)
    return _mutate(cwd, scope, now, fn)


def push_landing_batch(*, cwd: str, scope: str, items: List[Dict[str, Any]],
                       session: str, tid: Optional[str] = None,
                       now: Optional[float] = None) -> List[Dict[str, Any]]:
    """Commit all accepted landing rows and receipts in one owner transaction.

    Invalid records are reported individually, preserving the trigger's
    established partial-success contract; no reader sees a half-built batch.
    """
    def fn(r: Run) -> List[Dict[str, Any]]:
        _require_live(r)
        results = []
        for i, item in enumerate(items):
            try:
                event = _col_apply(r, "push", "landing", principal="child", by=session,
                                   item=item, tid=f"{tid}:{i}" if tid else None)
                results.append({"applied": event})
            except col_mod.CollectionError as exc:
                results.append({"error": str(exc)})
        from . import landing_receipts
        for i, result in enumerate(results):
            if "applied" not in result:
                continue
            token = landing_receipts.token_of(f"{tid}:{i}" if tid else "", items[i], session)
            rid = landing_receipts.request_id(r.state["run_id"], token)
            receipt = r.state.get("landing_receipts", {}).get(rid)
            if receipt is not None:
                receipt["batch_complete"] = all("applied" in v for v in results)
        return results
    return _mutate(cwd, scope, now, fn)


def record_landing_route(*, cwd: str, scope: str, tid: str, route: Dict[str, Any]) -> None:
    """Checkpoint a structured route after the owner committed the push.

    Replayed trigger pushes recover a crash between these two independent
    transactions. A trigger from an archived worker run cannot overwrite its
    successor's route. A final task may finish before its trigger is delivered;
    this checkpoint never restarts the worker run.
    """
    def fn(r: Run) -> None:
        if not tid.startswith(str(r.state["run_id"]) + "/"):
            raise FlowError("landing trigger belongs to another worker run")
        latest = r.state.get("landing_request_trigger")
        if latest and latest != tid:
            raise FlowError("landing trigger was superseded by a newer submission")
        route.update(trigger_id=tid, worker_run=r.state["run_id"], worker_round=round_of(r.state, r.chart),
                     routed_at=store_mod.utcnow())
        r.state["landing_request"] = route
        r.emit("landing_request_routed", **route)
    _mutate(cwd, scope, None, fn)


def collection_op(op: str, name: str, *, cwd: Optional[str] = None,
                  scope: Optional[str] = None, principal: str, session: str = "",
                  key: Any = None, item: Any = None, fields: Any = None,
                  now: Optional[float] = None, tid: Optional[str] = None) -> Dict[str, Any]:
    """push/set/remove on the run's collection ``name`` from outside the run
    (the daemon, an agent's MCP call, a person's CLI): under the run lock,
    after the time tick, with ``access`` enforced for ``principal``. A
    ``wait: until`` the change satisfies finishes in the same call. Returns
    :func:`status` with ``applied`` (the journaled event). ``tid`` marks a
    daemon trigger push (:func:`.collections.apply_push`)."""
    if op not in COLLECTION_OPS:
        raise FlowError(f"unknown collection operation {op!r} ({', '.join(COLLECTION_OPS)})")
    by = str(session or "").strip() or principal

    def fn(r: Run) -> Dict[str, Any]:
        _require_live(r)
        try:
            return _col_apply(r, op, name, principal=principal, by=by,
                              key=_typed_key(r, name, key), item=item, fields=fields,
                              tid=tid if op == "push" else None)
        except col_mod.CollectionError as exc:
            raise FlowError(str(exc)) from None

    ev = _mutate(cwd, scope, now, fn)
    out = status(cwd=cwd, scope=scope, now=now, tick=False)
    out["applied"] = ev
    return out


def _typed_key(r: "Run", name: str, key: Any) -> Any:
    """A key from outside (a CLI argument is text) read as the declared key
    field's type: ``"12"`` for an ``int`` key is 12, 12 for a ``str`` key is
    ``"12"``."""
    spec = _col_specs(r).get(name) or {}
    kfield = spec.get("key")
    if key is None or not kfield:
        return key
    ktype = ((spec.get("item") or {}).get(kfield) or {}).get("type")
    if ktype == "int" and isinstance(key, str):
        try:
            return int(key.strip())
        except ValueError:
            return key
    if ktype == "str" and isinstance(key, int) and not isinstance(key, bool):
        return str(key)
    return key


def _env_value(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _watch_every(watch: Dict[str, Any]) -> int:
    """Seconds between two checks of one record of a watched queue."""
    return max(int(watch.get("every") or col_mod.WATCH_DEFAULT_EVERY),
               col_mod.WATCH_MIN_EVERY)


def watch_next_due(r: Run) -> Optional[float]:
    """When :func:`watch_due` next hands out a probe for ``r``: the earliest
    ``last check + every`` over the unsettled records of its watched queues,
    ``math.inf`` when there is none, None when a record was never checked
    (its probe is due on the next pass). :func:`quiet_until` takes it as a
    bound, so the clock skips a run waiting on a watched queue only until its
    next check (claunch-lrt95.8.2.1)."""
    due = math.inf
    cols = r.state.get("collections") or {}
    checked = r.state.get("watch_checked") or {}
    for name, spec in _col_specs(r).items():
        watch = spec.get("watch")
        if not watch or spec.get("kind") != "queue":
            continue
        every = _watch_every(watch)
        seen = checked.get(name) or {}
        for rec in col_mod.unsettled(cols.get(name), spec):
            last = seen.get(str(rec.get(spec["key"])))
            if last is None:
                return None
            due = min(due, float(last) + every)
    return due


def watch_due(cwd: Optional[str] = None, scope: Optional[str] = None,
              now: Optional[float] = None) -> List[Dict[str, Any]]:
    """The watch probes to run now: one per unsettled record of each watched
    queue whose last check is ``every`` seconds old or more. Each check is
    recorded as made (``watch_checked``) when it is handed out. Entries:
    ``{collection, key, probe, env, on, timeout, cwd}``; ``env`` carries
    ``CFLOW_ITEM_<FIELD>``, ``CFLOW_<NAME>`` and ``CFLOW_SESSION``."""
    st = RunStore(cwd, scope)
    if not st.exists():
        return []
    out: List[Dict[str, Any]] = []
    with st.lock():
        r = Run.load(st, now)
        if r.status not in LIVE_STATUSES:
            return []
        session = driver_of(r.state)
        checked = r.state.setdefault("watch_checked", {})
        for name, spec in _col_specs(r).items():
            watch = spec.get("watch")
            if not watch or spec["kind"] != "queue":
                continue
            every = _watch_every(watch)
            seen = checked.setdefault(name, {})
            cs = (r.state.get("collections") or {}).get(name)
            live_keys = set()
            for rec in col_mod.unsettled(cs, spec):
                key = rec.get(spec["key"])
                live_keys.add(str(key))
                last = seen.get(str(key))
                if last is not None and r.now - float(last) < every:
                    continue
                seen[str(key)] = r.now
                env = {"CFLOW_SESSION": session}
                for ename, evalue in (spec.get("env") or {}).items():
                    if evalue is not None:
                        # upper case, like CFLOW_IN_*/CFLOW_DATA_* (doc 2.3)
                        env["CFLOW_" + str(ename).upper()] = \
                            str(evalue).replace("{session}", session)
                for field, value in rec.items():
                    if field in ("seq", "at", "by"):
                        continue
                    env["CFLOW_ITEM_" + re.sub(r"[^A-Za-z0-9]", "_", field).upper()] = \
                        _env_value(value)
                out.append({"collection": name, "key": key, "probe": watch.get("probe"),
                            "env": env, "on": copy.deepcopy(watch.get("on") or {}),
                            "timeout": WATCH_TIMEOUT, "cwd": str(st.cwd)})
            for k in [k for k in seen if k not in live_keys]:
                seen.pop(k, None)  # settled or removed records
        if out:
            r.save()
    return out


def watch_apply(cwd: Optional[str], scope: Optional[str], name: str, key: Any, code: int,
                now: Optional[float] = None) -> Dict[str, Any]:
    """Apply a watch probe's exit ``code`` to record ``key`` by the
    collection's ``watch.on`` (principal ``daemon``); ``collection_watch``
    records it. A code without an entry changes nothing and is not
    journaled; nor is a record that settled or went away meanwhile."""
    out: Dict[str, Any] = {"collection": name, "key": key, "code": code, "applied": False}

    def fn(r: Run) -> None:
        if r.status not in LIVE_STATUSES:
            out["reason"] = f"run is {r.status}"
            return
        specs = _col_specs(r)
        spec = specs.get(name)
        if not spec:
            out["reason"] = f"no collection {name!r}"
            return
        try:
            action = col_mod.watch_action(spec, int(code))
        except (TypeError, ValueError):
            action = None
        if not action:
            out["reason"] = "no action for this exit code"
            return
        live = [rec for rec in col_mod.unsettled((r.state.get("collections") or {}).get(name),
                                                 spec) if rec.get(spec["key"]) == key]
        if not live:
            out["reason"] = "the record settled or went away"
            return
        try:
            if action.get("remove"):
                _col_apply(r, "remove", name, principal=PR_DAEMON, by=PR_DAEMON, key=key)
                r.emit("collection_watch", collection=name, key=key, code=int(code),
                       removed=True)
            else:
                fields = dict(action.get("set") or {})
                _col_apply(r, "set", name, principal=PR_DAEMON, by=PR_DAEMON, key=key,
                           fields=fields)
                r.emit("collection_watch", collection=name, key=key, code=int(code),
                       fields=fields)
                out["fields"] = fields
            out["applied"] = True
        except col_mod.CollectionError as exc:
            r.emit("collection_watch", collection=name, key=key, code=int(code),
                   error=str(exc))
            out["reason"] = str(exc)

    _mutate(cwd, scope, now, fn)
    return out


def holders(name: str, session: str, cwds: List[str]) -> List[Tuple[str, str]]:
    """``(cwd, scope)`` of every live v2 run in ``cwds`` whose driver is
    ``session`` and whose chart declares collection ``name``."""
    return HolderIndex(name).holders(session, cwds)


#: ``(parent?, driver, status)`` of each run slot a :class:`HolderIndex` read,
#: by directory then scope, with the signature of the file it was read from
#: (claunch-g34h9). A landing probe scans every slot of every live session's
#: directory -- 3,080 slots in 21 directories on 2026-12-08 -- and a probe
#: comes minutes after the last, so the short probe cache never hit and each
#: probe parsed every run's whole state (0.59-0.63 s in-process, 1.0-2.4 s on
#: the daemon). Only the slots whose file changed are read now. A scan of a
#: directory replaces its entry, so a slot that is gone is dropped with it;
#: at most :data:`SUMMARY_DIRS` directories are kept, least recently scanned
#: dropped first.
SUMMARY_DIRS = 256
_SUMMARIES: Dict[str, Dict[str, Tuple[Any, Tuple[bool, str, str]]]] = {}
_summaries_lock = threading.Lock()


def _slot_signature(st: RunStore) -> Optional[Tuple[Any, ...]]:
    """What changes whenever the state :meth:`RunStore.load_state` reads can:
    the checkpoint's stat and SQLite's file change counter (header bytes
    24-27, bumped by every write transaction, as :mod:`.checkpoint` keys its
    own cache) -- plus the ``-wal`` file's stat for a database in WAL mode --
    or the stat of ``state.json`` when there is no checkpoint.
    None when neither file can be read -- the caller then reads the state."""
    try:
        fd = os.open(str(st.checkpoint_path), os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:
        try:
            info = os.stat(st.state_path)
        except OSError:
            return None
        return ("state", info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        header = os.read(fd, 28)
    except OSError:
        return None
    finally:
        os.close(fd)
    wal = None
    if header[18:19] == b"\x02":
        # WAL mode (header byte 18): a commit is written to ``-wal`` and the
        # main file -- its stat and change counter -- moves only at a WAL
        # checkpoint. Checkpoints are created in rollback mode
        # (:func:`.checkpoint.connect`), so this is a file switched by hand.
        try:
            w = os.stat(str(st.checkpoint_path) + "-wal")
            wal = (w.st_ino, w.st_size, w.st_mtime_ns)
        except FileNotFoundError:
            wal = ()
        except OSError:
            return None
    return ("checkpoint", info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            header[24:28], wal)


def _slot_summary(st: RunStore, known: Optional[Tuple[Any, Tuple[bool, str, str]]] = None
                ) -> Tuple[Optional[Tuple[bool, str, str]], Any]:
    """``(has a parent, driver, status)`` of the run in ``st`` -- None when its
    state cannot be read -- and the file signature it stands for (None: do
    not keep it). ``known`` is the ``(signature, summary)`` an earlier scan
    kept; it answers while the signature is unchanged.

    The signature is taken *before* the state is read, so a write landing
    between the two leaves a summary at least as new as its signature, and
    the next look reads again."""
    sig = _slot_signature(st)
    if sig is not None and known is not None and known[0] == sig:
        return known[1], sig
    try:
        state = st.load_state()
    except StoreError:
        return None, None
    return (bool(state.get("parent")), driver_of(state), str(state.get("status") or "")), sig


class HolderIndex:
    """:func:`holders` for many sessions over one reading of the slots.

    Every live run of a directory is read once, whoever drives it, and the
    answer for a session is a filter over what was read. A caller that asks
    for many sessions in one pass -- the merger grant asks for every live
    mesh member each minute, a landing route for each ancestor in turn --
    reads each slot once instead of once per session: with ~90 members over
    ~66 slots that pass was ~6000 state reads a minute on the daemon, the
    largest GIL holder beside screen replay while a restart's queue ran
    (claunch-cb65c). What was read is not re-read, so an instance answers as
    of its first look at each directory: make one per pass.
    """

    def __init__(self, name: str):
        self.name = name
        #: base directory -> [(scope, driver, status)] of its top-level runs,
        #: live or not: :meth:`holders` filters the live ones, and the landing
        #: probe's ``slots`` reads the rest off the same scan (claunch-g34h9)
        self._bases: Dict[str, List[Tuple[str, str, str]]] = {}
        #: (base, scope) -> whether its chart declares ``name``; read only for
        #: a run some caller asked about, as :func:`holders` always did
        self._declares: Dict[Tuple[str, str], bool] = {}

    def holders(self, session: str, cwds: List[str]) -> List[Tuple[str, str]]:
        session = str(session or "").strip()
        out: List[Tuple[str, str]] = []
        if not session:
            return out
        seen = set()
        for cwd in cwds or []:
            try:
                base = str(store_mod.resolve_cwd(cwd))
            except (OSError, ValueError):
                continue
            if base in seen:
                continue
            seen.add(base)
            for scope, driver, status in self.runs(base):
                if (status in LIVE_STATUSES and driver == session
                        and self.declared(base, scope)):
                    out.append((base, scope))
        return out

    def runs(self, base: str) -> List[Tuple[str, str, str]]:
        """``(scope, driver, status)`` of every top-level run of this daemon
        in ``base`` whose state reads, as of this instance's first look."""
        found = self._bases.get(base)
        if found is not None:
            return found
        found = []
        with _summaries_lock:
            prior = _SUMMARIES.get(base) or {}
        kept: Dict[str, Tuple[Any, Tuple[bool, str, str]]] = {}
        for scope in store_mod.list_scopes(base):
            if not store_mod.is_own(scope):
                continue  # another daemon's session of the same name
            summary, sig = _slot_summary(RunStore(base, scope), prior.get(scope))
            if summary is None:
                continue
            if sig is not None:
                kept[scope] = (sig, summary)
            if summary[0]:
                continue  # a nested delegation run holds no collections
            found.append((scope, summary[1], summary[2]))
        with _summaries_lock:
            _SUMMARIES.pop(base, None)
            _SUMMARIES[base] = kept
            while len(_SUMMARIES) > SUMMARY_DIRS:
                del _SUMMARIES[next(iter(_SUMMARIES))]
        self._bases[base] = found
        return found

    def declared(self, base: str, scope: str) -> bool:
        key = (base, scope)
        if key not in self._declares:
            try:
                chart = RunStore(base, scope).load_chart()
            except StoreError:
                self._declares[key] = False
            else:
                self._declares[key] = self.name in _chart_col_specs(chart)
        return self._declares[key]


_ENTER: Dict[str, Callable[[Run, str, ir.Node], None]] = {
    ir.T_TASK: _en_task, ir.T_WAIT: _en_wait, ir.T_SEQ: _en_seq, ir.T_COND: _en_cond,
    ir.T_CHOOSE: _en_choose, ir.T_LOOP: _en_loop, ir.T_CONCURRENT: _en_par,
    ir.T_TIMEOUT: _en_timeout, ir.T_MUTEX: _en_mutex, ir.T_TRY: _en_try, ir.T_GROUP: _en_group,
    ir.T_SCOPE: _en_scope, ir.T_CONTROL: _en_control,
    ir.T_INVOKE: _en_invoke, ir.T_AWAIT: _en_await,
}
