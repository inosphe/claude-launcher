"""Daemon side of cflow v2 ``triggers:`` (docs/cflow-v2.md 2.8, 4.5, 10).

The engine records a trigger in ``state.triggers`` when a node instance is
entered or left and moves on; :class:`.cflow2_clock.Cflow2Clock` claims the
records (:func:`..cflow2.runtime.claim_triggers`, at least once: a claim
left by an earlier boot is performed again) and hands each one to
:func:`perform`, then writes ``trigger_done``/``trigger_skipped``
(:func:`..cflow2.runtime.complete_trigger`). A push carries ``_tid`` per
record (:func:`trigger_tid`), so a second run of the same trigger changes
nothing in a v2 collection. Nothing here can hold a run: every "could not"
is a reason string.

* ``briefing`` / ``checks``: the v1 implementation
  (:func:`.cflow_clock.recompose_briefing`, :func:`.cflow_clock.request_checks`)
  aimed at the run's driver session; skipped when that session is not live.
* ``plan-round``: seal the driver session's plan and open the one of the
  record's (run, round) (:meth:`..plan.store.PlanStore.new_round`,
  claunch-r3j1o.1). Idempotent on (run, round); the driver need not be live.
  A record that carries neither is read off the run state instead of skipped
  (:func:`plan_round`, claunch-6rjgg).
* ``push`` / ``enqueue-landing``: facts measured now in the run's checkout
  (:func:`measure_facts`), ``each``/``item`` evaluated with the v2 expression
  language over ``{facts, each}``, then the record goes to the one run of the
  parent session that holds the collection -- a v2 run
  (:func:`..cflow2.runtime.holders`, pushed with principal ``child``). None,
  more than one, or one of each is a skip. A ``landing`` push is routed
  instead by :mod:`.landing_route` (:func:`push_landing`): ``parent:`` walks
  the direct ancestors, then the mesh leader beside the worker or one of
  them; ``leader:`` is the mesh
  leader only; a v1 run declaring ``landing_queue:`` counts as a holder
  (:func:`..cflow.engine.enqueue_landing`), and of several holders one is
  picked (a main run first, then the first in order).

The v1 side of the same bridge (a v1 worker whose parent holds a v2
``landing`` collection) reuses :func:`v2_holders` and :func:`push_v2` from
:meth:`.cflow_clock.TriggerClock._enqueue_landing`.
"""

from __future__ import annotations

import asyncio
import os
import logging
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from ..cflow import engine as cflow_engine, landing as cflow_landing, state as cflow_state
from ..cflow2 import expr as cflow2_expr, runtime, store as cflow2_store
from .session import delivery_wake

log = logging.getLogger("claunch.daemon.cflow2.triggers")

DO_BRIEFING = "briefing"
DO_CHECKS = "checks"
DO_PUSH = "push"
DO_ENQUEUE_LANDING = "enqueue-landing"
DO_PLAN_ROUND = "plan-round"
DO_LANDING_NUDGE = "landing-nudge"

#: The collection name that also reaches a v1 run's ``landing_queue:``.
LANDING = "landing"
#: The principal a trigger push writes as (docs 2.7 「주체」).
PRINCIPAL_CHILD = "child"

#: ``enqueue-landing`` is this push (docs 2.8).
ENQUEUE_LANDING_PUSH: Dict[str, Any] = {
    "to": f"parent:{LANDING}",
    "each": "$facts.in_review",
    "item": {
        "issue": "$each",
        "tip": "$facts.head",
        "branch": "$facts.branch",
        "requested_by": "$facts.session",
    },
}

#: Upper bound of one action (a briefing waits on the user's endpoint).
ACTION_TIMEOUT = 120.0

Result = Tuple[bool, str]


class PushError(Exception):
    """A push that cannot be performed: the message is the skip reason."""


# -- sessions and directories -------------------------------------------------


def _resolve(cwd: str) -> str:
    try:
        return str(Path(cwd).resolve())
    except OSError:
        return str(cwd)


def live_session(manager: Any, name: Optional[str], *, include_held: bool = False) -> Any:
    """The live session called ``name``, or None."""
    if not name:
        return None
    try:
        session = manager.get(name)
    except Exception:
        return None
    if getattr(session, "exited", True) and not (include_held and getattr(session, "held_at", None)):
        return None
    return session


def parent_of(manager: Any, session: Optional[str]) -> Optional[str]:
    """The session that created ``session`` (``sdef.parent``), or None. Read
    whether or not ``session`` is still alive: a request stands either way."""
    if not session:
        return None
    try:
        parent = manager.get(session).sdef.parent
    except Exception:
        return None
    return str(parent) if parent else None


def session_cwds(manager: Any, *extra: Optional[str]) -> List[str]:
    """Directories of the live sessions (where v2 runs are looked for), plus
    the directory of each named session in ``extra`` (live or not)."""
    out = set()
    try:
        sessions = list(manager.list())
    except Exception:
        sessions = []
    for s in sessions:
        if getattr(s, "exited", True):
            continue
        cwd = getattr(getattr(s, "sdef", None), "cwd", "") or ""
        if cwd:
            out.add(_resolve(cwd))
    for name in extra:
        if not name:
            continue
        try:
            cwd = manager.get(name).sdef.cwd or ""
        except Exception:
            cwd = ""
        if cwd:
            out.add(_resolve(cwd))
    return sorted(out)


# -- holders ------------------------------------------------------------------


def v2_holders(name: str, parent: str, cwds: Sequence[str],
               index: Optional["runtime.HolderIndex"] = None) -> List[Tuple[str, str]]:
    """Live v2 runs driven by ``parent`` that declare collection ``name``.
    ``index`` (a :class:`..cflow2.runtime.HolderIndex` for ``name``) is the
    reading shared by a caller that asks for several sessions in one pass."""
    try:
        if index is not None:
            found = index.holders(parent, list(cwds))
        else:
            found = runtime.holders(name, parent, list(cwds))
    except Exception as exc:  # noqa: BLE001 - an unreadable slot is not a holder
        log.debug("cflow2 holders(%s, %s) failed: %s", name, parent, exc)
        return []
    out = []
    for h in found or []:
        if isinstance(h, dict):
            out.append((str(h.get("cwd")), str(h.get("scope"))))
        else:
            cwd, scope = h[0], h[1]
            out.append((str(cwd), str(scope)))
    return out


def v1_landing_holders(parent: str) -> List[Tuple[str, Optional[str]]]:
    """``(cwd, run)`` of each v1 run of ``parent`` that holds a
    ``landing_queue:`` (``run`` None for the main run). The way
    :meth:`.cflow_clock.TriggerClock.v1_holders` finds the parent's runs
    (the v1 registry), over every directory it drives."""
    out: List[Tuple[str, Optional[str]]] = []
    try:
        dirs = sorted({c for c, s in cflow_state.known_runs() if s == parent})
    except Exception:
        return out
    for cwd in dirs:
        try:
            holder = cflow_engine.landing_queue_run(cwd=cwd, scope=parent)
        except Exception:
            holder = None
        if holder:
            out.append((cwd, None if holder == cflow_state.MAIN_RUN else holder))
    return out


def both_warning(parent: str, name: str, role: str = "parent") -> str:
    return (f"{role} {parent!r} holds {name!r} twice: a v1 run declaring "
            f"'landing_queue:' and a v2 run declaring the '{name}' collection; "
            "the target is ambiguous, nothing was pushed")


# -- facts and expressions -----------------------------------------------------


def measure_facts(cwd: str, session: str, work: Optional[str] = None,
                  expected_db: Optional[str] = None) -> Dict[str, Any]:
    """``$facts`` (docs 2.8), measured now. Blocking (git, the issue board).
    ``in_review`` is None when the board could not be read, and
    ``in_review_why`` then says which failure it was and whether a later pass
    can measure differently (:func:`board_failure`, claunch-bog3f).

    ``head`` and ``branch`` come from ``work`` -- the checkout the session
    actually works in -- when it is given, else from the run's checkout.
    The two differ for a session whose run was started at the main checkout
    and which then moved into a worktree: measuring the run's checkout there
    recorded the integration branch and its tip as the landing request
    (claunch-4zc51.1.2). ``checkout`` says which directory was measured."""
    where = work or cwd
    in_review, why = cflow_landing.in_review_probe(cwd, session, expected_db=expected_db)
    return {
        "head": cflow_landing.head(where),
        "branch": cflow_landing.branch(where),
        "in_review": in_review,
        # Which failure left in_review unknown, and whether waiting changes
        # it (claunch-bog3f): the push says the reason and retries what a
        # later pass can measure. Absent from a facts dict the caller built
        # itself, which reads as "cannot tell" -- no retry, as before.
        "in_review_why": (None if why is None else
                          {"reason": why.reason, "retryable": bool(why.retryable)}),
        "session": session,
        "checkout": where,
    }


def board_failure(facts: Dict[str, Any]) -> Tuple[str, bool]:
    """``(reason, retryable)`` for a facts dict whose ``in_review`` is None:
    the board read's own failure when it was measured, else the sentence v1
    has always used, with no retry."""
    why = facts.get("in_review_why") or {}
    if isinstance(why, dict) and why.get("reason"):
        return str(why["reason"]), bool(why.get("retryable"))
    return "the issue board could not be read", False


def _on_feature_branch(where: str) -> bool:
    branch = cflow_landing.branch(where)
    return bool(branch) and branch not in TRUNKS


def session_facts(manager: Any) -> Callable[[str, str], Dict[str, Any]]:
    """The default ``facts_fn``: :func:`measure_facts` in the checkout the
    session works in (:func:`.work_checkout.of_session`), which falls back
    to the run's checkout when nothing better is known.

    The work checkout is the transcript's newest ``cwd``, which is wherever
    the session last ``cd``-ed. A session that works in a worktree and ends
    a turn at the main checkout (on the trunk) or in a detached scratch
    worktree would then be measured there and refused. When the measured
    checkout is not on a feature branch and the run's checkout is, the run's
    checkout is the better answer and is measured instead."""
    from . import work_checkout, work_location

    def facts(cwd: str, session: str) -> Dict[str, Any]:
        try:
            work = work_checkout.of_session(manager, session)
            selected = work_location.read(session) if session else None
        except work_location.WorkLocationError as exc:
            return {"head": None, "branch": None, "in_review": None,
                    "session": session, "checkout": None,
                    "work_location_error": str(exc)}
        if selected is not None and not work:
            return {"head": None, "branch": None, "in_review": None,
                    "session": session, "checkout": None,
                    "work_location_error": "selected session is unavailable"}
        if selected is not None:
            from .. import cli_beads
            try:
                board = cli_beads.resolve(cwd)
                current_db = os.path.normcase(os.path.abspath(board.db)) if board else ""
                saved_db = (os.path.normcase(os.path.abspath(selected["board_db"]))
                            if selected["board_db"] else "")
            except (OSError, ValueError, KeyError) as exc:
                return {"head": None, "branch": None, "in_review": None,
                        "session": session, "checkout": None, "work_location_error": str(exc)}
            if current_db != saved_db:
                return {"head": None, "branch": None, "in_review": None,
                        "session": session, "checkout": None,
                        "work_location_error": "original board now resolves to a different database"}
        if selected is None and work and not _on_feature_branch(work) and _on_feature_branch(cwd):
            work = None
        facts = measure_facts(cwd, session, work, expected_db=saved_db if selected is not None else None)
        if selected is not None:
            facts["selected_worktree"] = work
        return facts

    return facts


def _repo_slug(url: str) -> Optional[str]:
    """``host/owner/repo`` (lowercase) for a remote URL -- the spelling the
    landing record keeps as ``data.landing.repo`` (:func:`.api`'s
    ``pr-preflight`` writes it). None for a local-path remote, which names no
    repository to compare."""
    from ..ghcli import parse_remote_url

    host, path = parse_remote_url(url)
    if not host or not path:
        return None
    return f"{host}/{path}".strip("/").lower()


def _checkout_repo_slugs(where: str) -> List[str]:
    """The ``host/owner/repo`` slugs a checkout's remotes name.

    Empty for a directory that is not a repository, for one with no remotes,
    and when every remote is a local path -- all of which are "this checkout
    names no repository", not "a different one"."""
    try:
        names = subprocess.run(["git", "-C", where, "remote"], check=False,
                               capture_output=True, text=True)
    except OSError:
        return []
    if names.returncode != 0:
        return []
    slugs: List[str] = []
    for remote in (r.strip() for r in names.stdout.splitlines()):
        if not remote:
            continue
        url = subprocess.run(["git", "-C", where, "remote", "get-url", remote],
                             check=False, capture_output=True, text=True)
        if url.returncode != 0:
            continue
        slug = _repo_slug(url.stdout.strip())
        if slug:
            slugs.append(slug)
    return slugs


def _names_record_repo(where: str, want: str) -> bool:
    """Does ``where`` fetch from the repository ``want`` names?

    Undecidable is not a mismatch: a checkout whose remotes name no
    repository at all (no remote, local-path remotes) keeps the old answer."""
    slugs = _checkout_repo_slugs(where)
    if not slugs or want in slugs:
        return True
    # ``want`` may leave the host out (``owner/repo``, the spelling ``gh -R``
    # takes): only the host may be missing. The same rule as
    # gates/landed_check._same_repo, which the probe applies (claunch-qyl62).
    return want.count("/") == 1 and any(
        s.split("/", 1)[-1] == want for s in slugs)


def _candidate_checkouts(record: Dict[str, Any], state: Dict[str, Any]) -> List[str]:
    """The checkouts a landing record can name, most authoritative first.

    ``data.landing.worktree`` is where the workflow's landing step writes it,
    but a run whose IR snapshot predates that write never gets the field: the
    record then has ``repo`` and no ``worktree``, and the routing fell back to
    the session's own directory (gds6-bjqm.1). ``result['branch-setup']`` is
    the run's other, older statement of the same fact -- ``branch-setup``
    reports the worktree it cut, and every workflow that writes the landing
    record has run it -- so it is the fallback.

    Order matters: an explicit ``worktree`` is the later, narrower statement,
    and is used whenever it is usable; the branch-setup checkout is only read
    when that one cannot be. Duplicates are dropped so a run that writes both
    the same path is tried once."""
    found: List[str] = []
    own = str(record.get("worktree") or "").strip()
    if own:
        found.append(own)
    setup = (((state.get("result") or {}).get("branch-setup") or {}).get("value")
             or {})
    if isinstance(setup, dict):
        cut = str(setup.get("worktree") or "").strip()
        if cut and cut not in found:
            found.append(cut)
    return found


def landing_checkout(cwd: str, scope: str) -> str:
    """The checkout the run's own landing record names, or "" (gds6-zvwm.3.3.1.1).

    ``data.landing.worktree`` is written by ``branch-setup`` and carried by
    the landing steps. A round that lands from another repository's worktree
    is measured there: its session checkout's tip is in its own repository's
    master, so measuring the session answered "already contained in master:
    nothing to land" about a branch that was never pushed. The record is the
    run's own statement about where its landing comes from, which is what
    :func:`measure_facts`'s transcript guess cannot be.

    A record is taken only when its ``worktree`` is a checkout of the
    repository its ``repo`` names (gds6-9wwj): a record whose two fields
    disagree would have the daemon measure and route some other repository's
    directory, which is the failure this record exists to prevent. The
    comparison is by remote-URL slug, as :func:`..gates.landed_check` makes
    it; a record that cannot decide the question (no ``repo``, a worktree
    whose remotes name no repository) keeps the old answer, the path.

    A record without a usable ``worktree`` -- the common case for a run
    started before the landing step wrote one -- falls back to the worktree
    ``branch-setup`` reported (:func:`_candidate_checkouts`, gds6-bjqm.1);
    without the fallback the routing measured the session's own checkout and
    called a branch that was never pushed "already contained in master".

    Empty for a run with no record (or a worktree since removed, or one that
    belongs to another repository): the caller then keeps the checkout it
    would have measured."""
    try:
        state = cflow2_store.RunStore(cwd, scope).load_state()
    except Exception:  # noqa: BLE001 - no run, unreadable run: no record
        return ""
    record = ((state.get("data") or {}).get("landing") or {})
    if not isinstance(record, dict):
        return ""
    want = str(record.get("repo") or "").strip().strip("/").lower()
    for where in _candidate_checkouts(record, state):
        if not Path(where).is_dir():
            continue
        if want and not _names_record_repo(where, want):
            log.info("landing record %s names %s, but its worktree %s is "
                     "another repository: ignored", scope, want, where)
            continue
        return where
    return ""


def landing_data(cwd: str, scope: str) -> Optional[Dict[str, Any]]:
    """The run data a landing refusal reads (``data.landing``), or None.

    The v2 trigger record carries the ``$data`` keys its push expressions
    read, so ``_push`` already hands the refusal the medium. The v1 clock's
    enqueue-landing path builds no such record and used to pass nothing, which
    left a ``pr`` medium measured against the local trunk (claunch-pv0ej).
    The run's own state answers the same question from the same slot.

    None for a run with no state (or an unreadable one, or no dict ``data``):
    :func:`landing_targets` reads that as "no medium recorded" and measures
    the local trunks, which is what this path did before."""
    try:
        state = cflow2_store.RunStore(cwd, scope).load_state()
    except Exception:  # noqa: BLE001 - no run, unreadable run: no medium
        return None
    data = state.get("data")
    return data if isinstance(data, dict) else None


def facts_in(where: str, facts: Dict[str, Any], session: str) -> Dict[str, Any]:
    """``facts`` with the head, branch and checkout measured in ``where``.

    ``in_review`` is kept from the given facts: it is the issue board's
    answer about the session, not about a checkout."""
    if not where:
        return facts
    return dict(facts, head=cflow_landing.head(where),
                branch=cflow_landing.branch(where), checkout=where)


#: Branches a landing request is never for: the integration branch itself.
#: A request measured on one of these was measured in the wrong checkout,
#: and its tip is already in the target -- the queue would mark it landed at
#: once (claunch-4zc51.1.2). Refused rather than pushed.
TRUNKS = ("master", "main")


#: What a refusal measured in the wrong checkout tells the session to do.
RETRY_HINT = "cd into the feature checkout and request the landing again"


def landing_targets(data: Optional[Dict[str, Any]]) -> Tuple[str, ...]:
    """The refs a refusal measures: the landing medium's target when the run
    records one, else the local trunks.

    A ``pr`` medium lands into the remote base, not into the local trunk: the
    two drift apart whenever the operator merges locally without pushing, and
    while local ``master`` is ahead the local reading calls a tip "already
    contained" that the remote base does not hold -- the request is dropped
    although there is everything to land (claunch-pv0ej). The remote-tracking
    ref is readable from the worker's checkout alone, so the docstring reason
    for reading the worker's checkout (the holder's is not read) still holds.

    ``remote`` and ``base`` are declared null in the workflow's landing record
    (``improv-worker-v2.yaml:636``) and carried through without a default, so
    the fallbacks here are the rule that workflow already states in prose
    ("$data.landing.base, 비었으면 master" at ``:806``/``:6061``) -- not a new
    one. Hardcoding ``origin/<base>`` instead would turn a null base into the
    ref ``origin/None``, which git cannot resolve: ``landed`` then answers
    ``None`` and the refusal silently passes, folding this defect's opposite
    (a wrong pass) into a green test run.

    A run that records no medium keeps the local trunks. The built-in
    ``ENQUEUE_LANDING_PUSH`` is one such run: it carries no ``$data`` key at
    all (``runtime._push_data_keys`` returns ``[]`` for it), so a medium rule
    keyed on "the medium is pr" would never fire for it and a rule keyed on
    its absence would misfire; the record is the only place that answers.

    No ``git fetch``: a stale tracking ref answers ``False`` ("not landed"),
    which does not refuse, and that is the safe direction -- the holder makes
    the final call. A network call in this path would also put latency on
    every trigger evaluation."""
    landing = ((data or {}).get("landing") or {}) if isinstance(data, dict) else {}
    if not isinstance(landing, dict):
        return TRUNKS
    if str(landing.get("medium") or "") != "pr":
        return TRUNKS
    remote = str(landing.get("remote") or "origin")
    base = str(landing.get("base") or "master")
    return (f"{remote}/{base}",)


def landing_refusal(facts: Dict[str, Any],
                    data: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Why a measured landing request must not be pushed, or None.

    Besides the branch name, the tip itself: a tip that is already an
    ancestor of the landing target has nothing left to merge, and the queue
    would mark the request landed at once -- the claunch-4zc51.1.2 outcome
    reached through a branch whose name is not a trunk (a branch with no
    commit of its own, a request raised before anything was committed). The
    targets are the ones the worker's checkout can read alone
    (:func:`landing_targets`); the holder's checkout is not read, because its
    HEAD moves while it merges and a stacked request's target (the parent's
    stack branch) is not what that checkout has checked out. A target git
    cannot answer for (no such ref here) is skipped, and ``landed`` answering
    ``None`` (cannot tell) is not a refusal either -- only ``True`` is, via
    truthiness, so the three-valued answer keeps its meaning.

    ``data`` is the run data the trigger record carries. Two callers pass
    ``None`` for two different reasons and the default serves both: the v1
    clock path used to measure without it (a gap, not a decision -- it now
    reads the run's ``data.landing`` and passes it), while a push that
    records no medium at all (the built-in ``ENQUEUE_LANDING_PUSH``) has
    nothing to pass and belongs on the local trunks."""
    where = facts.get("checkout") or "the run's checkout"
    branch = facts.get("branch")
    if not branch:
        return (f"HEAD is detached in {where}: a landing request names a branch, "
                f"nothing was pushed ({RETRY_HINT})")
    if branch in TRUNKS:
        return (f"{where} is on {branch}, the integration branch itself: this is "
                f"not the session's feature checkout, nothing was pushed ({RETRY_HINT})")
    head = facts.get("head")
    if head and facts.get("checkout"):
        for target in landing_targets(data):
            if cflow_landing.landed(str(facts["checkout"]), str(head), target):
                return (f"{branch} @ {str(head)[:12]} is already contained in {target}: "
                        f"there is nothing to land, nothing was pushed "
                        f"(measured in {where})")
    return None


def _value(spec: Any, env: Dict[str, Any]) -> Any:
    if isinstance(spec, str):
        return cflow2_expr.evaluate(spec, env)
    return spec


def expand_push(push: Dict[str, Any], facts: Dict[str, Any],
                data: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """The records a push writes: one per ``each`` element (one record when
    ``each`` is absent). ``data`` is the run data the trigger record carries
    (the ``$data`` keys its expressions read, as they were when it was
    queued). Raises :class:`PushError` with the skip reason."""
    env: Dict[str, Any] = {"facts": facts, "data": data or {}}
    each_spec = push.get("each")
    try:
        if each_spec is None:
            elements: List[Any] = [None]
        else:
            each = _value(each_spec, env)
            if each is None:
                raise PushError(f"'each' ({each_spec}) is null")
            if not isinstance(each, list):
                raise PushError(f"'each' ({each_spec}) is not a list")
            if not each:
                raise PushError(f"'each' ({each_spec}) is an empty list")
            elements = list(each)
        items = []
        for element in elements:
            scope_env = dict(env, each=element)
            items.append({str(k): _value(v, scope_env)
                          for k, v in (push.get("item") or {}).items()})
    except cflow2_expr.ExprError as exc:
        raise PushError(f"expression error: {exc}") from exc
    return items


def split_addr(to: Any) -> Tuple[str, str]:
    """``[target:]name`` -> (target, name); the target defaults to self."""
    text = str(to or "").strip()
    target, sep, name = text.rpartition(":")
    if not sep:
        return "self", text
    return target, name


def is_landing(trig: Dict[str, Any]) -> bool:
    """The trigger files a landing request: ``enqueue-landing``, or a push to
    ``parent:landing`` / ``leader:landing`` (routed by :func:`push_landing`)."""
    do = str(trig.get("do") or "")
    if do == DO_ENQUEUE_LANDING:
        return True
    if do != DO_PUSH:
        return False
    target, name = split_addr((trig.get("push") or {}).get("to"))
    return name == LANDING and target in ("parent", "leader")


# -- pushing -------------------------------------------------------------------


def push_v2(holder: Tuple[str, str], name: str, items: Iterable[Dict[str, Any]],
            session: str, tid: Optional[str] = None) -> Result:
    """Push ``items`` into a v2 run's collection as ``child``. Every record
    is tried; one refusal makes the trigger a skip whose reason counts what
    went in (those records stay; landing batches commit together). ``tid``
    names the trigger: record ``i`` carries ``<tid>:<i>`` so a second run of
    the same trigger (at least once, doc 2.8) is recognised."""
    hcwd, hscope = holder
    items, dropped = _fit_fields(holder, name, list(items))
    pushed: List[str] = []
    replayed: List[str] = []
    refused: List[str] = []
    if name == LANDING:
        try:
            batch_results = runtime.push_landing_batch(cwd=hcwd, scope=hscope, items=items,
                                                       session=session, tid=tid)
        except runtime.FlowError as exc:
            return False, str(exc)
    else:
        batch_results = None
    for i, item in enumerate(items):
        try:
            if batch_results is not None:
                out = batch_results[i]
                if "error" in out:
                    raise runtime.FlowError(out["error"])
            else:
                out = runtime.collection_op("push", name, cwd=hcwd, scope=hscope,
                                            principal=PRINCIPAL_CHILD, session=session, item=item,
                                            tid=f"{tid}:{i}" if tid else None)
        except runtime.FlowError as exc:
            refused.append(f"{_label(item)}: {exc}")
            continue
        if (out.get("applied") or {}).get("replay"):
            replayed.append(_label(item))
        else:
            pushed.append(_label(item))
    if refused:
        return False, _partial(f"{hscope}'s {name!r}", len(items), pushed + replayed, refused)
    parts = [f"pushed {', '.join(pushed)}"] * bool(pushed) + \
        [f"replay: already there {', '.join(replayed)}"] * bool(replayed) + \
        [f"fields the target does not declare were left out: {', '.join(dropped)}"] * bool(dropped)
    return True, f"{'; '.join(parts)} to {hscope}'s {name!r} (v2)"


def _fit_fields(holder: Tuple[str, str], name: str, items: List[Dict[str, Any]]
                ) -> Tuple[List[Dict[str, Any]], List[str]]:
    """``items`` without the fields the target collection does not declare,
    and the names of the non-null ones left out. A child's push may carry
    more than an older parent declares (improv-worker-v2's PR fields,
    claunch-yq80p.5); refusing the whole record for that would lose the
    landing request, so the extra fields go and the detail says so. A
    target whose declaration cannot be read gets the items unchanged (the
    push then reports its own error)."""
    from ..cflow2 import store as cstore

    try:
        chart = cstore.RunStore(*holder).load_chart()
        declared = set(((chart.meta or {}).get("collections") or {})[name]["item"])
    except Exception:  # noqa: BLE001 - the push reports what is wrong
        return items, []
    dropped: List[str] = []
    out = []
    for item in items:
        extra = [k for k in item if k not in declared]
        dropped += [k for k in extra if item[k] is not None and k not in dropped]
        out.append({k: v for k, v in item.items() if k in declared})
    return out, dropped


def _partial(where: str, total: int, pushed: List[str], refused: List[str]) -> str:
    """The skip reason of a push with refusals: counts, then each refusal."""
    head = f"{where} refused {len(refused)} of {total} record(s)"
    if pushed:
        head += f" ({len(pushed)} pushed and kept: {', '.join(pushed)})"
    return f"{head}: {'; '.join(refused)}"


def _label(item: Dict[str, Any]) -> str:
    for k in ("issue", "name", "key", "id"):
        if item.get(k) not in (None, ""):
            return str(item[k])
    return "1 record"


def push_v1(holder: Tuple[str, Optional[str]], parent: str,
            items: Sequence[Dict[str, Any]], session: str) -> Result:
    """Put ``items`` (``issue``, ``branch``, ``tip``, ``requested_by``) on a
    v1 run's landing queue: one :func:`..cflow.engine.enqueue_landing` call
    per (branch, tip, requested_by)."""
    hcwd, run = holder
    groups: Dict[Tuple[str, str, str], List[str]] = {}
    for item in items:
        issue = str(item.get("issue") or "").strip()
        tip = str(item.get("tip") or "").strip()
        if not issue or not tip:
            return False, ("a v1 landing queue takes records with 'issue' and 'tip'; "
                           f"got {sorted(k for k, v in item.items() if v not in (None, ''))}")
        key = (str(item.get("branch") or ""), tip, str(item.get("requested_by") or session))
        groups.setdefault(key, []).append(issue)
    added: List[str] = []
    renewed: List[str] = []
    refused: List[str] = []
    for (branch, tip, by), issues in groups.items():
        try:
            result = cflow_engine.enqueue_landing(issues, branch or None, tip, by=by,
                                                  cwd=hcwd, scope=parent, run=run)
        except cflow_engine.CflowError as exc:
            refused += [f"{i}: {exc}" for i in issues]
            continue
        added += result.get("added") or []
        renewed += result.get("renewed") or []
    if refused:
        return False, _partial(f"{parent}'s landing queue (v1)", len(items),
                               added + renewed, refused)
    if not added and not renewed:
        return True, f"already on {parent}'s landing queue (v1)"
    return True, (f"on {parent}'s landing queue (v1): "
                  + ", ".join([f"added {', '.join(added)}"] * bool(added)
                              + [f"renewed {', '.join(renewed)}"] * bool(renewed)))


def push_to_parent(manager: Any, *, session: str, name: str,
                   items: Sequence[Dict[str, Any]], cwds: Sequence[str],
                   tid: Optional[str] = None) -> Result:
    """Push into the one run of ``session``'s parent that holds ``name``.
    A ``landing`` push does not come here (:func:`push_landing`)."""
    parent = parent_of(manager, session)
    if not parent:
        return False, f"{session or 'this run'} has no parent session"
    v2 = v2_holders(name, parent, list(cwds) + session_cwds(manager, parent))
    v1 = v1_landing_holders(parent) if name == LANDING else []
    if not v2 and not v1:
        return False, f"parent {parent!r} has no live run that declares {name!r}"
    return _push_one(parent, "parent", v2, v1, session=session, name=name, items=items, tid=tid)


#: How many ancestors a ``leader:`` push looks through.
LEADER_HOPS = 8


def push_to_leader(manager: Any, *, session: str, name: str,
                   items: Sequence[Dict[str, Any]], cwds: Sequence[str],
                   tid: Optional[str] = None) -> Result:
    """Push into the nearest ancestor of ``session`` (its parent first)
    whose *main* run holds ``name`` (docs 2.8 ``leader:``). A side run or a
    nested run of an ancestor does not count: an independent child of a
    worker skips the worker's stack run and reaches the session above it.
    A ``landing`` push does not come here: it goes to the mesh leader
    (:func:`push_landing`)."""
    from ..cflow2 import store as cstore

    seen = {session}
    cur = parent_of(manager, session)
    if not cur:
        return False, f"{session or 'this run'} has no parent session"
    passed: List[str] = []
    index = runtime.HolderIndex(name)  # one reading of the slots for the whole walk
    while cur and cur not in seen and len(passed) < LEADER_HOPS:
        seen.add(cur)
        v2 = [h for h in v2_holders(name, cur, list(cwds) + session_cwds(manager, cur), index)
              if h[1] == cstore.main_scope(h[1])]
        v1 = [h for h in v1_landing_holders(cur) if h[1] is None] if name == LANDING else []
        if v2 or v1:
            return _push_one(cur, "leader", v2, v1, session=session, name=name,
                             items=items, tid=tid)
        passed.append(cur)
        cur = parent_of(manager, cur)
    return False, (f"no ancestor of {session!r} ({', '.join(passed)}) has a live main run "
                   f"that declares {name!r}")


def _push_one(owner: str, role: str, v2: List[Tuple[str, str]],
              v1: List[Tuple[str, Optional[str]]], *, session: str, name: str,
              items: Sequence[Dict[str, Any]], tid: Optional[str]) -> Result:
    """Push into the one holder of ``owner`` (``role`` names it in reasons);
    two holders, or a v1 and a v2 one, is a skip."""
    v2 = sorted(set(v2))
    if v2 and v1:
        msg = both_warning(owner, name, role)
        log.warning("cflow2 trigger push from %s: %s", session, msg)
        return False, msg
    if len(v2) + len(v1) > 1:
        where = [f"{c} {s}" for c, s in v2] + [f"{c} {r or 'main'} (v1)" for c, r in v1]
        return False, (f"{role} {owner!r} has {len(where)} runs declaring {name!r} "
                       f"({'; '.join(where)}); the target is ambiguous")
    if v2:
        return push_v2(v2[0], name, items, session, tid=tid)
    return push_v1(v1[0], owner, items, session)


def landing_slots(manager: Any, cwds: Sequence[str], *,
                  holders: Optional[Callable[..., Any]] = None) -> Callable[
        [str, Optional[str]], List[Tuple[str, Optional[str], str]]]:
    """The ``slots`` a :class:`.landing_route.Router` reads to tell a receiver
    that is absent from one that has not stood up yet (claunch-prcea).

    :func:`landing_holders` answers with LIVE runs only, so a leader between
    rounds -- or one whose run a restart has not restored yet -- reads exactly
    like a session that holds no landing queue. That conflation is the false
    warning this reads to remove: the same create body graded a warning at
    21:00 and a pass at 21:03, and the only thing that changed was `s29`'s
    leader run standing up.

    So this reads every slot a session drives in a checkout of the worker's
    repository that declares ``landing``, whatever its status, and reports the
    status. ``run`` is the slot's name in its scope. A run whose state cannot
    be read is left out: that establishes neither of the two answers, and
    :meth:`.landing_route.Router._not_live_yet` only reports what it saw.

    **v2 only.** A v1 leader's queue is a ``landing_queue:`` line in a
    ``.claunch`` run, and v1's registry prunes the entry of a run whose slot
    holds no state -- so it cannot tell "this run ended" from "this run was
    never there", which is the very distinction this reader exists to make.
    A v1 leader therefore keeps the old reading (a warning), which is no
    regression; the deferral is added only where it can be measured.

    ``holders`` is the :func:`landing_holders` closure the same Router reads.
    Given one, this answers off the scan that closure holds (claunch-g34h9):
    the Router asks ``slots`` only after ``holders`` found no live run, and
    a ``holders`` handed a cached scan re-reads before it says "nobody", so
    the scan this reads was taken for the same answer. Without one -- the
    create precheck, a stand-in ``holders`` -- the closure takes its own scan
    on first use and keeps it, as ``holders`` does: one route, one reading.
    """
    index_of = getattr(holders, "index", None)
    own: Dict[str, "runtime.HolderIndex"] = {}

    def _index() -> "runtime.HolderIndex":
        if callable(index_of):
            return index_of()
        if "index" not in own:
            own["index"] = runtime.HolderIndex(LANDING)
        return own["index"]

    def slots(session: str, repo: Optional[str]) -> List[Tuple[str, Optional[str], str]]:
        session = str(session or "").strip()
        if not session:
            return []
        index = _index()
        out = set()
        for cwd in list(cwds) + session_cwds(manager, session):
            try:
                base = str(cflow2_store.resolve_cwd(cwd))
            except (OSError, ValueError):
                continue
            if repo is not None and cflow_landing.common_dir_cached(base) != repo:
                continue
            for scope, driver, status in index.runs(base):
                if driver == session and index.declared(base, scope):
                    out.add((base, scope, status or "unknown"))
        return sorted(out, key=lambda s: (s[0], s[1] or ""))
    return slots


#: How long the probe path may answer from a slot scan it did not just take
#: (claunch-wgr5o). ``claunch gate landing-target`` walks the same Router a
#: push does, and every call read every slot again -- 1,549 slots, ~4 s per
#: request, measured by s7458-qf1 while the daemon sat idle between rounds.
#: Five seconds is short enough that a target which just moved is picked up
#: by the next probe, and the probe already treats its answer as a
#: prediction rather than a reservation.
LANDING_SCAN_TTL = 5.0


class _ScanCache:
    """Short-lived ``HolderIndex`` instances for the probe path.

    A :class:`..cflow2.runtime.HolderIndex` answers as of its first look at
    each directory, so it cannot outlive the TTL. The key is the collection
    and the set of directories: the *repo* a caller passes afterwards is a
    filter this closure applies per call over the same scan
    (``cflow_landing.common_dir(c) == repo``), so two repositories answered
    from one scan still get their own answers and the key does not need
    them.

    A **negative** answer (no holder) is never taken from a cached scan: a
    run that stood up inside the TTL would otherwise be invisible for the
    rest of it, and that misses a receiver instead of naming a wrong one.
    The closure re-reads once, in the same request, and the fresh index
    replaces the cached one -- so "nobody" always comes from a scan taken
    for that answer, and a stream of negatives costs one scan each.

    Not used by :func:`push_landing`: that writes to a receiver's queue and
    keeps its own fresh routing. ``scans``/``hits``/``misses`` are counters
    for tests and for reading a measurement, not state anything branches on.

    ``PROBE_SCAN_CACHE`` is one instance for the whole process, not one per
    app and not one per request, so a test that drives
    ``api._landing_target`` twice with the same directory set inside the TTL
    reads the first call's scan instead of taking its own; a test about what
    a scan *contains* builds its own ``_ScanCache`` (or clears the module
    one) rather than relying on a fresh scan per call.
    """

    def __init__(self, ttl: float = LANDING_SCAN_TTL, clock=None) -> None:
        self.ttl = float(ttl)
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._entries: Dict[Any, Tuple["runtime.HolderIndex", float]] = {}
        self.scans = 0
        self.hits = 0
        self.misses = 0

    def key(self, cwds: Sequence[str]) -> Tuple[str, Tuple[str, ...]]:
        return (LANDING, tuple(sorted({str(c) for c in cwds})))

    def get(self, key: Any) -> Tuple[Optional["runtime.HolderIndex"], bool]:
        with self._lock:
            found = self._entries.get(key)
            if found is not None and self._clock() - found[1] < self.ttl:
                self.hits += 1
                return found[0], True
            self.misses += 1
            return None, False

    def put(self, key: Any, index: "runtime.HolderIndex") -> None:
        with self._lock:
            self.scans += 1
            now = self._clock()
            for stale in [k for k, (_, born) in self._entries.items()
                          if now - born >= self.ttl]:
                del self._entries[stale]
            self._entries[key] = (index, now)

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {"scans": self.scans, "hits": self.hits,
                    "misses": self.misses, "ttl": self.ttl,
                    "entries": len(self._entries)}


#: The probe path's cache (``_landing_target``). The push path builds its
#: own fresh closure per request.
PROBE_SCAN_CACHE = _ScanCache()


def landing_holders(manager: Any, cwds: Sequence[str], *,
                    scan_cache: Optional[_ScanCache] = None) -> Callable[[str, str], List[Any]]:
    """The ``holders`` a :class:`.landing_route.Router` reads for a v2 push:
    each live v2 run of a session that declares ``landing`` and each v1 run
    that declares ``landing_queue:``, in a checkout of the worker's
    repository, ordered by directory then run.

    ``scan_cache`` lets the probe path reuse a recent slot scan
    (:class:`_ScanCache`, claunch-wgr5o): within the TTL the v2 half is
    answered from the scan the last probe took, and a "nobody" answer is
    re-read once before it is returned. The v1 half is read per call as it
    always was, and a caller that passes no cache -- every push -- gets the
    fresh reading this function has always given."""
    from ..cflow2 import store as cstore
    from .landing_route import Holder

    key = scan_cache.key(cwds) if scan_cache is not None else None
    hit = False
    state: Dict[str, Any] = {"index": None, "hit": False, "rechecked": False}
    if scan_cache is not None:
        found, hit = scan_cache.get(key)
        state["index"] = found
        state["hit"] = hit
    if state["index"] is None:
        # One reading of the slots for every session this closure is asked
        # about: a Router walks ancestors and the merger grant asks for every
        # live member (claunch-cb65c). The closure lives for one route, one
        # grant pass, or -- with a cache -- one TTL.
        state["index"] = runtime.HolderIndex(LANDING)
        if scan_cache is not None:
            scan_cache.put(key, state["index"])

    def ask(session: str, repo: Optional[str]) -> List[Holder]:
        index = state["index"]
        out: List[Holder] = []
        for c, sc in sorted(set(v2_holders(LANDING, session,
                                           list(cwds) + session_cwds(manager, session),
                                           index))):
            if repo is None or cflow_landing.common_dir_cached(c) == repo:
                out.append(Holder(c, sc, sc == cstore.main_scope(sc), "v2"))
        for c, run in v1_landing_holders(session):
            if repo is None or cflow_landing.common_dir_cached(c) == repo:
                out.append(Holder(c, run, run is None, "v1"))
        return sorted(out, key=lambda h: (h.cwd, h.run or ""))

    def holders(session: str, repo: Optional[str]) -> List[Holder]:
        out = ask(session, repo)
        if out or not state["hit"] or state["rechecked"]:
            return out
        # The scan that said "nobody" may be the one taken before this
        # session's run stood up. Read once more, for this answer, before
        # concluding there is no receiver (claunch-wgr5o).
        state["rechecked"] = True
        state["index"] = runtime.HolderIndex(LANDING)
        if scan_cache is not None:
            scan_cache.put(key, state["index"])
        return ask(session, repo)

    # The scan this closure answers from now, for ``landing_slots`` to read
    # instead of taking its own (claunch-g34h9).
    holders.index = lambda: state["index"]  # type: ignore[attr-defined]
    return holders


class Retry(str):
    """A trigger that could not be performed this pass because an input was
    not answerable now -- the issue board another writer held, the leader's
    queue between rounds -- so the clock performs it again a little later
    instead of ending it as skipped (claunch-5dvvn, claunch-bog3f).

    It is a ``str`` so every reader of a trigger's reason reads it as before;
    the clock alone looks at the type. Only a failure that a later attempt
    can measure differently is marked: a refusal a later pass would measure
    the same way (no issue in_review, a landing record naming another
    checkout) ends the trigger as before, so the driver's protocol sees it
    at once. The reason names the failure -- that is what makes the retry
    decidable and a skipped request diagnosable from the journal."""


class Deferred(Retry):
    """The reason a landing push found no live queue where one exists: the
    receiver's slot declares ``landing`` and is between rounds (``done`` until
    the next round's run stands up) or not restored yet
    (:attr:`.landing_route.Target.deferred`)."""


def push_landing(manager: Any, mesh: Any, *, cwd: str, session: str, target: str,
                 items: Sequence[Dict[str, Any]], cwds: Sequence[str],
                 tid: Optional[str] = None, origin: Optional[Tuple[str, str]] = None) -> Result:
    """A landing request (``parent:landing`` or ``leader:landing``) onto the
    queue :class:`.landing_route.Router` names: for ``parent`` the nearest
    direct ancestor that can merge, else the mesh leader beside the worker
    or one of its ancestors; for
    ``leader`` the mesh leader only. The detail says who was passed over."""
    from . import landing_route_cache
    from .landing_route import Router

    holders = landing_holders(manager, cwds)
    # Same record as the landing-target probe (claunch-9hb8z.1): the leader
    # last found is checked against live state before any search.
    router = Router(manager, mesh, holders,
                    slots=landing_slots(manager, cwds, holders=holders),
                    route_cache=landing_route_cache.DEFAULT)
    found = router.independent(cwd, session) if target == "leader" else router.stacked(cwd, session)
    if getattr(found, "from_record", False):
        log.info("cflow2 enqueue-landing from %s: leader %r from the route record",
                 session, found.owner)
    if found.holder is None:
        if found.deferred and not found.undecidable:
            log.info("cflow2 enqueue-landing from %s: queue not live yet: %s",
                     session, found.deferred)
            return False, Deferred(found.why)
        log.warning("cflow2 enqueue-landing from %s: no merge target: %s", session, found.why)
        return False, found.why
    h = found.holder
    if h.version == "v2":
        ok, detail = push_v2((h.cwd, str(h.run)), LANDING, items, session, tid=tid)
    else:
        ok, detail = push_v1((h.cwd, h.run), str(found.owner), items, session)
    from ..cflow2.store import RunStore
    if origin and tid and RunStore(*origin).exists():
        from ..cflow2 import landing_receipts

        route = {"owner": str(found.owner), "owner_cwd": h.cwd,
                 "owner_scope": str(h.run or found.owner), "worker": session,
                 "issues": [i["issue"] for i in items],
                 "tip": items[0].get("tip") if items else None,
                 "route_state": "queued" if ok else "partial",
                 "supported": h.version == "v2"}
        if h.version == "v2":
            owner_state = RunStore(h.cwd, str(h.run)).load_state()
            route["owner_run"] = owner_state["run_id"]
            route["request_id"] = landing_receipts.routed_request_id(owner_state, tid)
        runtime.record_landing_route(cwd=origin[0], scope=origin[1], tid=tid, route=route)
    return ok, found.note() + detail + _nudge_route_note(mesh, session, found.owner)


def _nudge_route_note(mesh: Any, worker: str, owner: Any) -> str:
    """Where the worker's nudge to the queue's owner session must go, when that
    differs from the owner's name as a handle (claunch-ayloh): a same-spelled
    handle in the worker's own mesh may be another daemon's member."""
    route = getattr(mesh, "landing_route", None)
    if not route or not owner:
        return ""
    try:
        found = route(worker, str(owner))
    except Exception:  # noqa: BLE001 - the note is advice, never a failure
        return ""
    if not found:
        return ""
    return (f" -- nudge route: `claunch mesh send {found['mesh']} {found['to']} \"...\"`"
            f" ({owner!r} is that member of {found['mesh']!r} on this daemon; a"
            f" same-named handle in another mesh may be a different daemon's session)")


# -- one trigger ----------------------------------------------------------------


def _driver(cwd: str, scope: str) -> str:
    try:
        from ..cflow2 import store as cstore

        return runtime.acting_session(cstore.RunStore(cwd, scope).load_state()) or ""
    except Exception:
        return ""


async def perform(manager: Any, cwd: str, scope: str, trig: Dict[str, Any], *,
                  cwds: Sequence[str] = (),
                  facts_fn: Optional[Callable[[str, str], Dict[str, Any]]] = None,
                  driver: Optional[str] = None, mesh: Any = None) -> Result:
    """Perform one claimed trigger of the v2 run in (cwd, scope).
    ``(performed, detail)``; never raises for an ordinary failure."""
    from . import cflow_clock

    do = str(trig.get("do") or "")
    if driver is None:
        driver = await asyncio.to_thread(_driver, cwd, scope)
    if do == DO_CHECKS and driver:
        # A held driver is asleep, not gone: the request wakes it and is
        # typed after the respawn (claunch-t1r9j).
        try:
            held = manager.get(driver)
        except Exception:
            held = None
        if held is not None and cflow_clock.is_held(held):
            return await cflow_clock.request_checks(
                held, cflow_clock.waking_deliver(manager, driver, by="cflow2-checks"))
    if do in (DO_BRIEFING, DO_CHECKS):
        session = live_session(manager, driver, include_held=do == DO_CHECKS)
        if session is None:
            return False, (f"the driver session {driver!r} is not live" if driver
                           else "the run has no driver session")
        if do == DO_CHECKS:
            async def deliver(block: str) -> bool:
                try:
                    with delivery_wake("cflow2"):
                        return bool(session.queue_delivery(block))
                except Exception:
                    log.exception("cflow2 trigger delivery to %r failed", driver)
                    return False
            return await cflow_clock.request_checks(session, deliver)
        return await cflow_clock.recompose_briefing(session)
    if do == DO_PLAN_ROUND:
        return await asyncio.to_thread(plan_round, driver, trig, cwd=cwd, scope=scope)
    if do == DO_LANDING_NUDGE:
        return await landing_nudge(mesh, driver, trig)
    if do in (DO_PUSH, DO_ENQUEUE_LANDING):
        if not driver:
            return False, "the run has no driver session"
        push = ENQUEUE_LANDING_PUSH if do == DO_ENQUEUE_LANDING else (trig.get("push") or {})
        # A push to parent:landing / leader:landing is a landing request too
        # and gets the same checks (claunch-c4zwi).
        return await asyncio.to_thread(
            _push, manager, cwd, driver, push, is_landing(trig), list(cwds),
            facts_fn or session_facts(manager), trigger_tid(cwd, scope, trig),
            trig.get("data"), mesh, scope)
    return False, f"this daemon has no trigger action named {do!r}"


def _minutes_since(iso: Any) -> Optional[int]:
    if not iso:
        return None
    try:
        from datetime import datetime, timezone

        at = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        return max(0, int((datetime.now(timezone.utc) - at).total_seconds() // 60))
    except ValueError:
        return None


def landing_nudge_text(driver: str, trig: Dict[str, Any]) -> Optional[str]:
    """The two-line reminder the daemon sends for ``landing-nudge``
    (claunch-az237.16), in the shape the workflow's agent reminder used
    (improv-worker-v2 ``landing-nudge``, 「두 번째부터」); ``None`` when the
    record names no owner to send it to."""
    landing = trig.get("landing") or {}
    req = landing.get("request") or {}
    owner = str(req.get("owner") or "")
    if not owner or req.get("failure"):
        return None
    issues = [str(i) for i in (req.get("issues") or []) if i] or \
        ([str(landing["issue"])] if landing.get("issue") else [])
    what = ", ".join(issues) or "(이슈 없음)"
    tip = str(req.get("tip") or "?")
    n = int(landing.get("nudge") or 1)
    minutes = _minutes_since(req.get("routed_at"))
    since = f"요청 후 {minutes}분" if minutes is not None else "요청 시각 모름"
    return (f"{driver} -> {owner} [nudge] {what} in_review — LANDING REQUEST @ {tip}.\n"
            f"{n}번째 재촉(데몬 송신), {since}. 착지 아직(프로브 기준). "
            f"바뀐 값 없음.")


async def landing_nudge(mesh: Any, driver: Optional[str], trig: Dict[str, Any]) -> Result:
    """``landing-nudge``: send the landing request's owner a reminder from
    the driver (claunch-az237.16). Not sent -- and said why -- when the run
    has no driver, no mesh, or its request did not queue (``NOT queued``:
    the agent's own landing-nudge step tells the person and the leader).

    No definition queues this any more: claunch-az237.20 removed the repeated
    reminder from improv-worker-v2's landing wait (a request is nudged once,
    as the agent's own step, and the long wait tells the person through
    :meth:`..cflow2_clock.Cflow2Clock.landing_wait_notices`). The action stays
    because a run started before that change still has the trigger in its
    definition and its queued records must still run."""
    if not driver:
        return False, "the run has no driver session"
    landing = trig.get("landing") or {}
    req = landing.get("request") or {}
    if req.get("failure"):
        return False, f"the landing request was not queued: {req['failure']}"
    text = landing_nudge_text(driver, trig)
    if text is None:
        return False, "the landing request has not routed yet (no owner to remind)"
    name = str(landing.get("mesh") or "")
    if mesh is None or not name:
        return False, "the run has no mesh to send the reminder on"
    to = str(req["owner"])
    route = getattr(mesh, "landing_route", None)
    found = route(driver, to, name) if route else None
    if found:
        name, driver, to = found["mesh"], found["from"], found["to"]
    try:
        sent = await mesh.send(name, driver, to, text, type="nudge",
                               **({"sender_is_handle": True} if found else {}))
    except Exception as exc:  # noqa: BLE001 - a failed send is reported, not raised
        return False, f"reminder to {req['owner']} not sent: {exc}"
    return True, f"reminder #{landing.get('nudge')} sent to {req['owner']} ({sent.get('id')})"


def plan_round(driver: Optional[str], trig: Dict[str, Any], store: Any = None, *,
               cwd: Optional[str] = None, scope: Optional[str] = None) -> Result:
    """``plan-round``: the driver's plan moves to the record's round. The
    session's own write path (the plan API) is not used: the daemon is the
    store's process, and the write is the driver's own plan.

    A record queued by a process older than the ``run``/``round`` fields
    carries neither (:func:`..cflow2.runtime._queue_triggers`, claunch-6rjgg):
    the run the record belongs to still names both, so they are read off its
    state (:func:`_state_round`) rather than skipped."""
    if not driver:
        return False, "the run has no driver session"
    run = str(trig.get("run") or "")
    rnd = _record_round(trig)
    if not run or rnd is None:
        state_run, state_round = _state_round(cwd, scope)
        run = run or state_run
        rnd = state_round if rnd is None else rnd
    if not run or rnd is None:
        return False, "the trigger record carries no run and round"
    from ..plan import store as plan_store
    from . import paths
    try:
        plans = store or plan_store.PlanStore(paths.plan_db())
        res = plans.new_round(driver, driver, run=run, round=rnd)
    except plan_store.PlanError as exc:
        return False, f"plan store: {exc}"
    key = plan_store.round_key(run, rnd)
    if not res["opened"]:
        return True, f"plan of {driver} unchanged: {res['why']}"
    sealed = (res.get("sealed") or {}).get("key")
    return True, (f"plan of {driver} opened round {key}" + (f", sealed {sealed}" if sealed else "")
                  + (f", carried {', '.join(res['carried'])}" if res["carried"] else ""))


def _record_round(trig: Dict[str, Any]) -> Optional[int]:
    """The ``round`` a trigger record carries, or ``None`` (a bool is not a
    round, and neither is a string)."""
    rnd = trig.get("round")
    return rnd if isinstance(rnd, int) and not isinstance(rnd, bool) else None


def _state_round(cwd: Optional[str], scope: Optional[str]) -> Tuple[str, Optional[int]]:
    """``(run id, round)`` read off the run state -- the reading the recorder
    makes (:func:`..cflow2.runtime.round_of`, claunch-6rjgg). ``("", None)``
    when there is no run there to read or it cannot be read."""
    if not cwd or not scope:
        return "", None
    from ..cflow2 import store as cstore
    try:
        st = cstore.RunStore(cwd, scope)
        if not st.exists():
            return "", None
        state = st.load_state()
        chart = st.load_chart()
    except Exception:  # noqa: BLE001 -- a trigger never holds the run
        return "", None
    try:
        return str(state.get("run_id") or ""), runtime.round_of(state, chart)
    except Exception:  # noqa: BLE001
        return str(state.get("run_id") or ""), None


def trigger_tid(cwd: str, scope: str, trig: Dict[str, Any]) -> str:
    """A trigger's name across runs: its run id (or slot) and its id."""
    return f"{trig.get('run') or f'{cwd}|{scope}'}/{trig.get('id') or ''}"


def _push(manager: Any, cwd: str, session: str, push: Dict[str, Any], landing: bool,
          cwds: List[str], facts_fn: Callable[[str, str], Dict[str, Any]],
          tid: Optional[str] = None, data: Optional[Dict[str, Any]] = None,
          mesh: Any = None, scope: str = "") -> Result:
    target, name = split_addr(push.get("to"))
    if target not in ("parent", "leader") or not name:
        return False, ("a trigger pushes to 'parent:<collection>' or 'leader:<collection>', "
                       f"not {push.get('to')!r}")
    facts = facts_fn(cwd, session)
    if facts.get("work_location_error"):
        return False, f"work location cannot be used: {facts['work_location_error']}"
    routed_in = cwd
    if landing:
        # The run's landing record names the checkout it lands from. A round
        # working in another repository's worktree must be measured there:
        # its session checkout's tip is no evidence about the round's tip
        # (gds6-zvwm.3.3.1.1).
        recorded = landing_checkout(cwd, scope)
        selected = facts.get("selected_worktree")
        if (selected and recorded and
                os.path.normcase(os.path.realpath(selected)) != os.path.normcase(os.path.realpath(recorded))):
            return False, "landing record does not match the selected worktree"
        if recorded:
            routed_in = recorded
            facts = facts_in(recorded, facts, session)
        # The v1 trigger's reasons, word for word where they apply.
        if not facts.get("head"):
            return False, f"no commit readable in {cwd}"
        if facts.get("in_review") is None:
            # The board read says which failure it was, and whether a later
            # pass can measure differently: another writer's lock is retried,
            # a missing board is not (claunch-bog3f).
            reason, retryable = board_failure(facts)
            return False, (Retry(reason) if retryable else reason)
        if not facts.get("in_review"):
            return False, f"{session} holds no issue in_review (no landing request on the board)"
        refused = landing_refusal(facts, data)
        if refused:
            log.warning("cflow2 enqueue-landing from %s refused: %s", session, refused)
            return False, refused
    try:
        items = expand_push(push, facts, data)
    except PushError as exc:
        return False, str(exc)
    if name == LANDING:
        # The router reads the repository from this checkout's common dir, so
        # it must be the one the round lands from -- the same one the refusal
        # above measured. Handing it the slot directory kept routing to the
        # session's repository and dropped the round's landing holder
        # (gds6-zvwm.3.3.1.1).
        return push_landing(manager, mesh, cwd=routed_in, session=session, target=target,
                            items=items, cwds=cwds, tid=tid, origin=(cwd, scope))
    to = push_to_leader if target == "leader" else push_to_parent
    return to(manager, session=session, name=name, items=items, cwds=cwds, tid=tid)


async def perform_bounded(manager: Any, cwd: str, scope: str, trig: Dict[str, Any],
                          timeout: float = ACTION_TIMEOUT, **kw: Any) -> Result:
    """:func:`perform` with an upper bound and every exception turned into a
    reason, for the clock."""
    try:
        return await asyncio.wait_for(perform(manager, cwd, scope, trig, **kw), timeout)
    except asyncio.TimeoutError:
        return False, f"the {trig.get('do')!r} action did not finish within {timeout:g}s"
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - a trigger never fails the clock
        log.exception("cflow2 trigger %s of %s/%s failed", trig.get("do"), cwd, scope)
        return False, f"error: {exc}"
