"""A cflow v2 run gate posted into a session thread (claunch-1kd6q).

A parent session may post a child's gate as well as its own (claunch-sfyz8):
the child has to be one the parent is already the one to answer -- a live or
held child ``flow_gates`` lists -- and the child's own directory is what the
gate is read from. That is what lets a parent hand its children's pending
questions to the person in one place instead of describing them in prose.

The agent's ``thread_ask`` may name an open gate of its own run instead of
writing a free-form question: ``gate`` is the ask's id (``ask2-...``) or a
``chooser: user`` choice's instance. This module (a) reads that gate out of the
run and turns it into a thread entry -- a short description and the buttons the
run panel or the notification card would show, (b) applies the person's answer
through the same path those surfaces use (``asks.human_approve`` for an ask,
``runtime.select`` with ``CALLER_USER`` for a choice), and (c) tells a reader
whether a gate entry is still open, so a card the person answered in the run
panel does not keep offering buttons here.

The run is the authority, never the entry: the entry keeps a snapshot of the
gate for the pane to draw, and the answer is validated by the run at the moment
the person presses.

Only the two gates a thread can present as question-and-buttons are handled --
an open ask and a ``chooser: user`` choice. A move request, a loop or visit
limit is answered through its own run-page control and is not posted here.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from ..cflow2 import asks as cflow_asks
from ..cflow2 import ir as cflow_ir
from ..cflow2 import runtime as cflow_runtime
from ..cflow2 import store as cflow_store
from ..threads import store as thread_store

KIND_ASK = "ask"
KIND_CHOICE = "choice"

#: Reuse of the run-state read behind one ``(cwd, scope)`` pair (claunch-52tf7).
#:
#: Both callers of :func:`states_of` ride a poll -- the thread pane asks
#: ``GET /api/threads/index`` every 3 s (``threads-history.js`` ``POLL_MS``)
#: -- and each poll used to ask the same runs again. On the daemon that served
#: this issue's measurement that was 100 open gate asks over 55 distinct
#: ``(cwd, scope)`` pairs: 55 ``cflow2`` status reads, **3.7-4.0 s** of the
#: poll's wall clock, against 0.4 s for the rest of the answer.
#:
#: **Why a time-to-live cannot fix this.** One full pass costs more than the
#: 2-3 s a card may lag: measured here, a pass takes 2.5-4.5 s, so the entries
#: a pass fills at its start expire before that same pass ends. A 3 s TTL
#: therefore thrashed -- one warm pass measured 3366 ms, not 0.1 ms -- and any
#: TTL long enough to cover the pass (>= 5 s) lets the next poll or two read
#: the same answer, which is the staleness the TTL was supposed to bound.
#:
#: **What is reused instead: the answer as long as the run's own files are
#: unchanged.** A run change is a write to its checkpoint (or its state json
#: when no checkpoint exists), and ``Run.save`` writes only when something
#: moved. So the cache keeps the (device, inode, size, mtime) of those files
#: beside the answer, and a poll re-reads a run exactly when that signature
#: moved -- by this daemon, the CLI, or another process. A warm pass is 55
#: signature reads (measured 0.02-0.03 s) and the answer is as fresh as the
#: file it came from.
#:
#: :data:`RUN_STATE_MAX_AGE` stays as the backstop for what a stat cannot see
#: (a filesystem that stamps mtime coarser than a write, a mount that reports
#: a stale size). It is a ceiling on a blind spot, not the usual path, and it
#: is set where its own cost is invisible: re-reading every slot once an hour
#: is 55 reads, about 2.7 s an hour -- 2 ms per poll amortized at the pane's
#: 3 s poll. A shorter ceiling would be a guaranteed stall of the whole answer
#: at that interval, which is the latency this issue exists to remove.
#:
#: The cache is per process and deliberately not shared between daemons: it
#: holds what this daemon's own reads returned, and a second process reads the
#: same files at its own moment.
RUN_STATE_MAX_AGE = 3600.0

#: A bound on how many slots the cache keeps. It tracks the runs the board's
#: gate asks name (55 at the measurement), so this is headroom, not a limit a
#: normal daemon reaches; it exists so a long-lived daemon does not grow a slot
#: per run it ever saw.
RUN_STATE_CACHE_MAX = 512

#: An entry: the signature of the run's files, when it was read, and the facts.
_RunStateEntry = Tuple[Tuple, float, Tuple[bool, bool, FrozenSet, FrozenSet]]
_RUN_STATE: Dict[Tuple[str, str], _RunStateEntry] = {}
_RUN_STATE_LOCK = threading.Lock()


def _clock() -> float:
    """The cache's clock, for :data:`RUN_STATE_MAX_AGE`. A test that must cross
    it drives this rather than sleeping."""
    return time.monotonic()


def clear_run_state_cache() -> None:
    """Drop every cached run state. For tests, and for a caller that knows a
    run changed in a way its files' signature did not record."""
    with _RUN_STATE_LOCK:
        _RUN_STATE.clear()


def invalidate_run_state(cwd: str, scope: str) -> None:
    """Forget one slot, for a write this process just made."""
    with _RUN_STATE_LOCK:
        _RUN_STATE.pop((cwd, scope), None)


def signature_of(gates: List[dict]) -> Tuple[Optional[str], bool]:
    """``(value, reused)`` for ``gates``, without reading a run (claunch-6vnkx).

    The thread store's ``stamp`` aggregates the threads table only, and a gate
    settles in the run -- answered in the run panel, timed out, the run moved
    on -- without a thread write, so that stamp stays put while the 「답변
    대기」 count changes. ``value`` is the run side of the same question: the
    gate entries themselves and the stat :func:`_signature` of every slot
    :func:`states_of` would read for them. ``states_of`` depends on nothing
    else -- an entry with a receipt is ``answered`` without a read, and a read
    is decided from the run's stored files, never from ``now`` -- so equal
    values give the same answer, up to what a stat cannot see.

    ``reused`` says :func:`states_of` would answer every slot from the cache
    right now: an entry with this signature, younger than
    :data:`RUN_STATE_MAX_AGE`. Only then may a caller skip ``states_of`` on an
    equal ``value``. A slot the cache would read again -- aged out, dropped by
    :func:`invalidate_run_state`/:func:`clear_run_state_cache`, or a read that
    failed and was not kept -- is exactly a slot whose answer the stat alone
    does not vouch for, so the caller reads it. ``value`` does not move for
    that read: when the run answers as before, nothing observable changed.

    A slot is a few ``stat`` calls (55 slots: 0.02-0.03 s, claunch-52tf7)
    where a cold ``states_of`` was 3.4-6.0 s. ``(None, False)`` when a slot
    cannot be stat'ed."""
    slots = sorted({(g.get("cwd") or "", g.get("scope") or "")
                    for g in gates if isinstance(g, dict) and not g.get("result")})
    parts: list = [json.dumps(gates, sort_keys=True, ensure_ascii=False, default=str)]
    reused = True
    now = _clock()
    for cwd, scope in slots:
        if not cwd or not scope:
            continue
        try:
            signature = _signature(cwd, scope)
        except Exception:  # noqa: BLE001 - a slot that cannot be stat'ed promises nothing
            return None, False
        with _RUN_STATE_LOCK:
            hit = _RUN_STATE.get((cwd, scope))
        if hit is None or hit[0] != signature or now - hit[1] >= RUN_STATE_MAX_AGE:
            reused = False
        parts.append((cwd, scope, signature))
    return hashlib.blake2b(repr(parts).encode(), digest_size=8).hexdigest(), reused


def _signature_paths(st: "cflow_store.RunStore") -> Tuple:
    """The files :func:`_signature` stats, in the order it stats them.

    These are the ones a status read opens: ``RunStore.load_state`` prefers
    the checkpoint and falls back to the state projection, and ``load_chart``
    does the same for the chart (:mod:`..cflow2.store`). The slot directory
    itself is last, so a file appearing in it -- a receipt beside a run, a run
    where there was none -- moves the signature too. **A loader that grows a
    fourth file must add it here**: the test
    ``test_the_signature_covers_the_files_a_status_read_opens`` records the
    paths a real status read opens (through both loader branches) and fails
    when one of them is not in this list (claunch-52tf7 review).

    The directory entry was suspected of invalidating every busy run, because
    ``journal.jsonl`` is appended on each commit. Measured, that is not what it
    does (``test_a_quiet_tick_and_a_journal_append_do_not_move_the_signature``):
    appending to a journal that already exists moves the file's mtime, not the
    directory's, and a commit that appends also rewrites the checkpoint, which
    the signature already covers. What the directory does react to is a file
    being created or removed in the slot, which no run write does.
    """
    return (st.checkpoint_path, st.state_path, st.chart_path, st.dir)


def _signature(cwd: str, scope: str) -> Tuple:
    """What the run at this slot is, as far as a stat can tell.

    The checkpoint is authoritative once it exists (:mod:`..cflow2.checkpoint`),
    and the chart is included because ``describe`` reads it; a slot with none
    of the files signs as ``(None, None, None, ...)``, which a run appearing
    later moves.

    Two events that compare equal here are two events with the same size,
    inode and mtime -- a write that leaves all of them alone is the one case
    this cannot see, and :data:`RUN_STATE_MAX_AGE` bounds it. A reader never
    sees a half-written file: the checkpoint is a SQLite transaction and the
    ``state.json``/``chart.json`` projections go through
    ``atomic.replace`` (scratch file + ``os.replace``), and the checkpoint is
    committed before the projections (:meth:`..cflow2.store.RunStore.commit`),
    which is the order this signature is read in.
    """
    st = cflow_store.RunStore(cwd, scope)
    out = []
    for path in _signature_paths(st):
        try:
            info = os.stat(path)
        except OSError:
            out.append(None)
        else:
            out.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
    return tuple(out)


def _read_run_state(cwd: str, scope: str) -> Tuple[bool, bool, FrozenSet, FrozenSet]:
    """The part of a run's status a gate decision needs, reused while the run's
    files are unchanged (see :data:`RUN_STATE_MAX_AGE`).

    Only these four facts are kept, not the status payload: the payload carries
    every active task's rendered prompt, and a reader that wants one asks for
    it (`cflow2 status`) rather than finding it here. Two properties of that
    choice are deliberate (claunch-52tf7 review, s7458):

    * **Nothing here is computed from ``now``.** ``describe`` turns timestamps
      into remaining time and deadline crossings; a cached one would freeze
      while the run's files stood still. Liveness is the run's own stored
      ``status``, and the ask and choice sets are ids, so the answer cannot age
      inside the cache.
    * **Nothing here is mutable.** They are ``bool``s and ``frozenset``s, so a
      caller may hand the value around without copying it and cannot change
      what the next caller sees.

    **A failed read is not kept.** It is the ``unknown`` state, which keeps the
    ask counted, so reusing it would not hide a question -- but it would hide
    the run becoming readable again for up to :data:`RUN_STATE_MAX_AGE`, and a
    read that raised is the one answer most likely to differ next time. The
    cost of not keeping it is a retry on the next poll of a slot that is
    already failing.

    **The slot is keyed by ``(cwd, scope)``, not by run id.** A scope that
    restarts its run (a new ``run`` in the same slot) keeps the key, and is
    seen because the restart rewrites the state: the signature moves and the
    next call reads again. Only a restart that left every file's size and
    mtime identical would be missed, and :data:`RUN_STATE_MAX_AGE` bounds that.
    """
    key = (cwd, scope)
    try:
        signature = _signature(cwd, scope)
    except Exception:  # noqa: BLE001 - a slot we cannot stat is read the old way
        signature = None
    now = _clock()
    if signature is not None:
        with _RUN_STATE_LOCK:
            hit = _RUN_STATE.get(key)
        if hit is not None and hit[0] == signature and now - hit[1] < RUN_STATE_MAX_AGE:
            return hit[2]
    try:
        payload = cflow_runtime.status(cwd=cwd, scope=scope, tick=False)
        readable = True
    except Exception:  # noqa: BLE001 - an unreadable run is not a closed gate
        payload, readable = None, False
    value = (
        readable,
        bool(payload and payload.get("status") in cflow_runtime.LIVE_STATUSES),
        frozenset(a.get("ask") for a in (payload or {}).get("asks") or []),
        frozenset(c.get("instance") for c in (payload or {}).get("choices") or []),
    )
    if signature is not None and readable:
        with _RUN_STATE_LOCK:
            if len(_RUN_STATE) >= RUN_STATE_CACHE_MAX:
                _prune_run_state(now)
            _RUN_STATE[key] = (signature, now, value)
    return value


def _prune_run_state(now: float) -> None:
    """Make room in the cache (called holding :data:`_RUN_STATE_LOCK`): drop
    slots past :data:`RUN_STATE_MAX_AGE`, and if none had aged out clear it,
    since a full cache of fresh slots means this daemon reads more runs than
    the bound was sized for, and starting over costs one batch of reads."""
    for key, (_signature, at, _value) in list(_RUN_STATE.items()):
        if now - at >= RUN_STATE_MAX_AGE:
            del _RUN_STATE[key]
    if len(_RUN_STATE) >= RUN_STATE_CACHE_MAX:
        _RUN_STATE.clear()

#: What is typed into the session when a person answers a gate from its thread.
NUDGE_ANSWERED = (
    "cflow2: a person answered this run's gate in a session thread "
    "({what}) -- call flow_status and continue"
)


def _error(message: str) -> thread_store.ThreadError:
    """The thread layer's own error type: the route maps it (and only it) to a
    JSON status, so a run-side refusal must arrive as one of these or it would
    leave the handler as a 500."""
    return thread_store.ThreadError(message)


def _run_status(cwd: str, scope: str) -> Dict[str, Any]:
    try:
        return cflow_runtime.status(cwd=cwd, scope=scope, tick=False)
    except (cflow_runtime.FlowError, cflow_store.StoreError) as exc:
        raise _error(f"cannot read the run at {scope!r}: {exc}") from None


def _find_ask(payload: Dict[str, Any], wanted: str) -> Optional[Dict[str, Any]]:
    for a in payload.get("asks") or []:
        if wanted in (a.get("ask"), a.get("instance")):
            return a
    # A label is a convenience for a caller that read flow_status by eye; it is
    # only accepted while it names exactly one open ask.
    by_label = [a for a in payload.get("asks") or []
                if wanted and wanted in (a.get("label"), a.get("node"))]
    return by_label[0] if len(by_label) == 1 else None


def _is_person_choice(c: Dict[str, Any]) -> bool:
    """Whether a payload choice is a person's -- read from the set the runtime
    now carries (``choosers``), falling back to the single string a payload
    written before ``chooser: [user, parent]`` existed still has."""
    return cflow_ir.CHOOSER_USER in set(c.get("choosers") or [c.get("chooser") or ""])


def _find_choice(payload: Dict[str, Any], wanted: str) -> Optional[Dict[str, Any]]:
    for c in payload.get("choices") or []:
        if not _is_person_choice(c):
            continue
        if wanted in (c.get("instance"),):
            return c
    by_label = [c for c in payload.get("choices") or []
                if _is_person_choice(c)
                and wanted and wanted in (c.get("label"), c.get("node"))]
    return by_label[0] if len(by_label) == 1 else None


def _options_of(gate: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for o in gate.get("options") or []:
        name = str(o.get("name") or "")
        if not name:
            continue
        out.append({"name": name, "description": str(o.get("description") or ""),
                    **cflow_runtime.option_view(o),
                    "unavailable": name in set(gate.get("unavailable") or [])})
    return out


def children_of(manager: Any, session: str) -> Dict[str, str]:
    """``{name: cwd}`` of ``session``'s children whose gate it may post.

    The set is ``flow_gates``' own (``cflow2/mcp._live_children``): a child
    that is still running, and one that exited while held -- a hold stops the
    child's program, not its run, and its question stays open for the parent
    (claunch-7vf2z). A child whose directory is unknown is left out: its run
    cannot be read from here."""
    out: Dict[str, str] = {}
    try:
        names = manager.children(session)
    except Exception:  # noqa: BLE001 - no manager, no child run to post
        return out
    for name in names:
        try:
            sess = manager.get(name)
            sdef = sess.sdef
        except Exception:  # noqa: BLE001
            continue
        ended = bool(getattr(sess, "exited", False))
        held = ended and bool(getattr(sess, "held_at", None))
        if ended and not held:
            continue
        cwd = str(getattr(sdef, "cwd", "") or "").strip()
        if cwd:
            out[str(getattr(sdef, "name", name) or name)] = cwd
    return out


def _child_scope(scope: str, own: str, children: Dict[str, str]) -> Tuple[str, str]:
    """``(child, cwd)`` for a gate the asking session posts for a child of it.

    Only a child ``children`` carries is accepted -- the range ``flow_gates``
    lists -- and only its main run: a side or nested run of a child is not
    what the parent is shown there."""
    child = cflow_store.session_of(scope)
    # A child on another daemon is not this daemon's to read, even when the
    # name matches one of this session's children.
    if not cflow_store.is_own(scope) or child not in children:
        raise _error(
            f"a thread posts a gate of your own run or of a child's run: {scope!r} is "
            f"neither {own!r} nor a live child of it (flow_gates lists the children whose "
            "gates you may post)")
    if cflow_store.side_of(scope) is not None or cflow_store.NESTED_SEP in str(scope):
        raise _error(f"only a child's main run carries a gate a thread can post: {scope!r}")
    return child, children[child]


def resolve(owner: str, spec: Any, *, cwd: Optional[str] = None,
            children: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """The gate ``spec`` names, as the snapshot a thread entry keeps.

    ``spec`` is the gate id, or ``{"gate": id, "cwd": ..., "scope": ...}``. The
    run is the asking session's own -- every one of its slots: its main run, a
    side run or a nested delegation run under them -- so an agent cannot post a
    gate of somebody else's run by naming it (claunch-1kd6q.1). ``cwd``
    defaults to the caller's working directory (the MCP tool sends it) and
    ``scope`` to ``owner`` (qualified by this daemon).

    A parent may also post a gate of a **child's** run (claunch-sfyz8): the
    child must be one ``children`` carries -- the live or held children
    ``flow_gates`` lists, which the parent is already the one to answer -- and
    its own directory is read from that map, not from the caller's. That is
    the same range as ``flow_gates``, so the thread and the run panel offer the
    same gates.
    """
    child = ""
    if isinstance(spec, dict):
        wanted = str(spec.get("gate") or spec.get("ask") or spec.get("choice") or "").strip()
        cwd = str(spec.get("cwd") or "").strip() or cwd
        child = str(spec.get("child") or "").strip()
        scope = str(spec.get("scope") or "").strip() or child or owner
    else:
        wanted = str(spec or "").strip()
        scope = owner
    if not wanted:
        raise _error("gate is required: the ask id (ask2-...) or a user choice's instance")
    cwd = cwd or os.getcwd()
    try:
        scope = cflow_store.normalize_scope(scope)
        own = cflow_store.normalize_scope(owner)
    except cflow_store.StoreError as exc:
        raise _error(str(exc)) from None
    mine = (cflow_store.session_of(scope) == cflow_store.session_of(own)
            and cflow_store.is_own(scope))
    if not mine:
        child, cwd = _child_scope(scope, own, children or {})
    else:
        child = ""

    payload = _run_status(cwd, scope)
    if payload.get("status") not in cflow_runtime.LIVE_STATUSES:
        raise _error(f"the run at {scope!r} is not live (status {payload.get('status')!r}); "
                     "nothing is waiting on a person there")

    ask = _find_ask(payload, wanted)
    choice = None if ask else _find_choice(payload, wanted)
    if not ask and not choice:
        raise _error(f"no open gate {wanted!r} on the run at {scope!r} -- it may have been "
                     "answered, or it is a choice only the agent may take. Call flow_status "
                     "for what is open now")

    common = {
        "run": payload.get("run"), "workflow": payload.get("workflow"),
        "cwd": str(cflow_store.resolve_cwd(cwd)), "scope": scope,
        "child": child or None,
        "opened_at": (ask or choice).get("opened_at"),
        "result": None,
    }
    if ask:
        return {**common, "kind": KIND_ASK, "ask": ask.get("ask"),
                "instance": ask.get("instance"), "label": ask.get("label"),
                "prompt": ask.get("prompt") or "", "title": ask.get("title"),
                "options": [{"name": o.get("name"), "description": o.get("description") or "",
                             **cflow_runtime.option_view(o)}
                            for o in ask.get("options") or []],
                "unavailable": [], "resolution": ask.get("resolution"),
                "require_reason": False, "urgent": bool(ask.get("urgent"))}
    unavailable = [str(u) for u in choice.get("unavailable") or []]
    return {**common, "kind": KIND_CHOICE, "ask": None,
            "instance": choice.get("instance"), "label": choice.get("label"),
            "prompt": choice.get("prompt") or "", "title": None,
            "options": [{"name": o.get("name"), "description": o.get("description") or "",
                         **cflow_runtime.option_view(o)}
                        for o in choice.get("options") or []],
            "unavailable": unavailable, "resolution": None,
            "require_reason": bool(choice.get("require_reason")),
            "urgent": False}


def render(gate: Dict[str, Any]) -> Tuple[str, str, List[str]]:
    """``(text, type, choices)`` for the thread entry the gate becomes.

    The text is the short description the pane shows above the buttons; the
    type and choices are the ask contract the store validates the answer
    against. A gate whose answer set the thread cannot draw (one option, more
    than ten, or a name too long for the ask schema) is refused here with the
    reason, rather than posted as a card that cannot be answered.
    """
    from . import threads_api   # lazy: threads_api imports this module

    options = _options_of(gate)
    names = [o["name"] for o in options]
    label = gate.get("label") or gate.get("instance") or ""
    prompt = (gate.get("prompt") or "").strip()
    # A gate of a child's run names the child: the pane shows several threads'
    # worth of questions, and "which session is waiting" is the first thing the
    # person needs (claunch-sfyz8).
    who = f"**{gate['child']}** · " if gate.get("child") else ""
    head = f"{who}**{label}** — {prompt}" if prompt else f"{who}**{label}**"
    lines = [head]
    if any(o["description"] or o["unavailable"] for o in options):
        for o in options:
            note = f" — {o['description']}" if o["description"] else ""
            if o["unavailable"]:
                note += " (지금은 선택 불가)"
            lines.append(f"- `{o['name']}`{note}")
    where = f"cflow2 런 `{gate.get('scope')}`"
    if gate.get("workflow"):
        where += f" · {gate['workflow']}"
    lines.append(where)

    if gate.get("kind") == KIND_ASK and set(names) == {cflow_runtime.ASK_APPROVE,
                                                       cflow_runtime.ASK_DECLINE}:
        return "\n".join(lines), "approve", []
    # Only the options the run would take now are the ask's contract: the pane
    # draws the unavailable ones disabled, and the store refuses them.
    choices = [o["name"] for o in options if not o["unavailable"]]
    if not (threads_api.ASK_CHOICES_MIN <= len(choices) <= threads_api.ASK_CHOICES_MAX):
        raise _error(
            f"this gate offers {len(choices)} option(s) that can be taken now; a thread card draws "
            f"{threads_api.ASK_CHOICES_MIN}..{threads_api.ASK_CHOICES_MAX}. Answer it in the run "
            "panel, or ask the person with qa_ask instead")
    if any(len(n) > threads_api.ASK_CHOICE_MAX for n in choices):
        raise _error("an option name is too long for a thread card; answer this gate in the run panel")
    return "\n".join(lines), "choice", choices


def apply(gate: Dict[str, Any], decision: Optional[str], note: Optional[str] = None) -> Dict[str, Any]:
    """Apply the person's ``decision`` to the run and return its receipt.

    The same calls the run panel makes: ``asks.human_approve`` (a person's
    answer to an ask, which also withdraws a routed question and wakes the
    driver) and ``runtime.select`` with ``CALLER_USER``. A gate that closed in
    the meantime is refused with the run's own reason.
    """
    cwd, scope = gate.get("cwd"), gate.get("scope")
    if not cwd or not scope:
        raise _error("the gate entry does not name its run")
    reason = (note or "").strip() or None
    try:
        if gate.get("kind") == KIND_ASK:
            # An answer the ask itself names is that option and goes through
            # verbatim -- an ask with ``options`` may name one "approve" or
            # "deny" (improv-worker-v2's landing-channel-join-gate offers
            # approve/reject). Folding such a name into the approval default
            # made the run refuse the press its own card offered ("is a
            # decision: name an option ..."), the same trap
            # ``cflow2_approve.approve`` kept. Only a name the ask does not
            # offer is read as the card's shorthand: "deny" for the run's
            # ``decline``, and nothing at all for the approval default.
            names = {str(o.get("name") or "").casefold() for o in _options_of(gate)}
            said = str(decision or "").strip()
            if said.casefold() in names:
                given, deny = said, False
            else:
                deny = said.casefold() in ("deny", cflow_runtime.ASK_DECLINE)
                given = None
            payload = cflow_asks.human_approve(
                gate.get("instance"), decision=given, decline=deny, reason=reason,
                by="user", cwd=cwd, scope=scope)
            answered = payload.get("answered") or {}
            receipt = {"kind": KIND_ASK, "decision": decision,
                       "ask": answered.get("ask") or gate.get("ask"),
                       "run": payload.get("run") or gate.get("run"),
                       "run_status": payload.get("status")}
        else:
            payload = cflow_runtime.select(gate.get("instance"), str(decision or ""), reason,
                                           caller=cflow_runtime.CALLER_USER, cwd=cwd, scope=scope)
            try:
                cflow_asks.nudge_driver(
                    NUDGE_ANSWERED.format(what=f"{gate.get('label') or gate.get('instance')}: "
                                               f"{decision}"), cwd=cwd, scope=scope)
            except Exception:  # noqa: BLE001 - the answer is recorded either way
                pass
            receipt = {"kind": KIND_CHOICE, "decision": decision,
                       "run": payload.get("run") or gate.get("run"),
                       "run_status": payload.get("status")}
    except (cflow_runtime.FlowError, cflow_store.StoreError) as exc:
        raise thread_store.Conflict(str(exc)) from None
    # This is a write to the run this process just made, so the cached state
    # that says the gate is open is wrong now. Drop it rather than wait for the
    # next poll to notice through the signature (claunch-52tf7): the signature
    # covers writes made elsewhere, and this one is ours and costs a dict pop.
    invalidate_run_state(cwd, scope)
    return receipt


def states_of(gates: List[dict]) -> List[str]:
    """The state of each gate entry, in order: ``open``/``closed``/``answered``/
    ``unknown`` (claunch-8aw16.1).

    This is the one place that decides whether a run still waits on a gate, and
    it marks each entry it is given (``gate["state"]``) as a side effect so a
    caller can annotate a response copy without reading the answer twice. The
    run is the authority: an entry carrying the run's receipt is ``answered``,
    a run this host cannot read is ``unknown``, a run that is no longer live is
    ``closed``, and a live run that no longer lists the gate is ``closed`` too.

    Two layers ask the same question and must not grow two answers: the thread
    read annotates the cards it draws (:func:`annotate`), and the 「답변 대기」
    aggregates drop the asks whose gate is closed (:mod:`daemon.threads_api`).
    A caller outside those two — a nudge that should stop once the gate is gone,
    for one — can use this directly and does not have to re-derive the rule.

    Entries are read in batches: one run-status read per (cwd, scope) pair,
    never one per gate, and that read is reused while the run's files are
    unchanged (:func:`_read_run_state`) because both of its callers ride a
    poll. Which gate is settled is still decided per call from the gates
    given: only the run state is reused, so an ask that appears is judged
    against the run as it stands, never against a cached list of asks.
    """
    out: List[str] = []
    groups: Dict[Tuple[str, str], List[int]] = {}
    for i, gate in enumerate(gates):
        if not isinstance(gate, dict):
            out.append("unknown")
            continue
        out.append("")
        if gate.get("result"):
            gate["state"] = "answered"
            out[-1] = "answered"
            continue
        groups.setdefault((gate.get("cwd") or "", gate.get("scope") or ""), []).append(i)
    for (cwd, scope), indexes in groups.items():
        if not cwd or not scope:
            for i in indexes:
                gates[i].setdefault("state", "unknown")
                out[i] = gates[i]["state"]
            continue
        readable, live, asks, choices = _read_run_state(cwd, scope)
        for i in indexes:
            gate = gates[i]
            if not readable:
                # The read failed, so this host does not know whether the run
                # still waits on it. Folding that into ``closed`` (what the
                # bare ``live`` check did) hides a question that may still be
                # open -- a status read takes no lock (`tick=False`), so a
                # driver writing state at that moment can raise -- and makes
                # the card say the gate was handled when nobody knows it was.
                # ``unknown`` keeps the ask in the 「답변 대기」 list and the
                # card draws the pane's "read it in the run panel" line.
                state = "unknown"
            elif not live:
                state = "closed"
            elif gate.get("kind") == KIND_ASK:
                state = "open" if gate.get("ask") in asks else "closed"
            else:
                state = "open" if gate.get("instance") in choices else "closed"
            gate["state"] = state
            out[i] = state
    return out


def still_waited(states: List[str]) -> List[bool]:
    """Which gates a run still waits on, given :func:`states_of`'s answer.

    ``closed`` and ``answered`` are both settled: the 「답변 대기」 list counts
    only a gate the person can still press. ``unknown`` stays counted — an
    unreadable run is not evidence that the question went away.
    """
    return [state not in ("closed", "answered") for state in states]


def annotate(messages: List[dict]) -> None:
    """Mark each gate entry in a thread read ``open`` or ``closed``.

    The pane's poll reads the thread, so this is where a gate the person
    answered in the run panel (or one whose run moved on) stops offering
    buttons. It is done on the response copy only: the stored entry keeps the
    person's answer and the run's receipt, and the run stays the authority.
    """
    gates = [gate for m in messages
             if isinstance(gate := (m.get("data") or {}).get("gate"), dict)]
    states_of(gates)
