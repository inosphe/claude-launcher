"""One live main run per session, across the cflow v1 and v2 engines (claunch-9hq34).

A session's MCP server carries both engines' tools: v1's ``status`` /
``start`` / ``report`` / ``next`` / ``select`` and v2's ``flow_*``. Each engine
keeps its runs in its own store (``.cflow/runs/<scope>`` and
``.cflow2/runs/<scope>``) and, until this module, neither looked at the other.
So a session created with the v1 ``improv-worker`` run asked ``flow_status``
first, was told "no cflow2 run here; start one with flow_start", called
``flow_start("improv-worker")`` (refused: no v2 definition of that name), and
then started ``improv-worker-v2`` beside the v1 run it had been given -- two
live runs in one session (s1059-a, 2026-11-25).

The rule both engines' agent doors now share:

* a ``status`` that finds no run of its own engine names the OTHER engine's
  live run in the same session, with the tools that drive it, and drops its
  own "start one" advice;
* a ``start`` is refused while the other engine holds a live main run in the
  same session -- ``force`` included: retiring the other engine's run is a
  person's ``abort``, which no agent tool performs.

Only the main run counts. v1 sub runs and v2 side / nested runs are side
tracks of a main run and stay outside the rule. Every reader here is best
effort: an unreadable store answers "no live run", so the hint never breaks
the call it hangs on.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

#: The tools an agent drives each engine's run with, as the payloads name them.
V1_TOOLS = "the cflow v1 tools: status, report, next, select"
V2_TOOLS = "the cflow v2 tools: flow_status, flow_report, flow_select"

#: The person's command that ends a run of each engine.
V1_ABORT = "claunch cflow abort"
V2_ABORT = "claunch cflow2 abort"

#: v1 statuses a run does not come back from.
V1_ENDED = ("done", "aborted")


def session_of(scope: Optional[str]) -> Optional[str]:
    """The session a scope's MAIN run belongs to: the scope without its
    ``@<daemon>`` qualifier, or ``None`` for a v2 side (``+``) or nested
    (``~``) scope and for an empty one."""
    scope = str(scope or "").strip()
    if not scope or "+" in scope or "~" in scope:
        return None
    return scope.split("@", 1)[0] or None


def v1_live(cwd: Optional[str], session: Optional[str]) -> Optional[Dict[str, Any]]:
    """The live v1 main run of ``session`` in ``cwd``, or ``None``."""
    if not session:
        return None
    try:
        from .cflow import state as state_mod

        scope = state_mod.normalize_scope(session)
        token = state_mod.push_scope(scope)
        run_token = state_mod.push_run(state_mod.MAIN_RUN)
        try:
            if not state_mod.has_run(cwd):
                return None
            state = state_mod.load_state(cwd)
        finally:
            state_mod.pop_run(run_token)
            state_mod.pop_scope(token)
    except Exception:  # noqa: BLE001 - a hint never breaks its call
        return None
    if state.get("status") in V1_ENDED:
        return None
    return {
        "engine": "cflow v1",
        "workflow": str(state.get("workflow") or ""),
        "run": str(state.get("run_id") or ""),
        "status": str(state.get("status") or ""),
        "step": str(state.get("current") or ""),
        "tools": V1_TOOLS,
        "abort": V1_ABORT,
    }


def v2_live(cwd: Optional[str], session: Optional[str]) -> Optional[Dict[str, Any]]:
    """The live v2 main run of ``session`` in ``cwd``, or ``None``."""
    if not session:
        return None
    try:
        from .cflow2 import runtime
        from .cflow2 import store as store2

        st = store2.RunStore(cwd, session)
        if not st.exists():
            return None
        state = st.load_state()
    except Exception:  # noqa: BLE001 - a hint never breaks its call
        return None
    if state.get("status") not in runtime.LIVE_STATUSES:
        return None
    active = state.get("active")
    nodes = [str(k) for k in active] if isinstance(active, (list, tuple, dict)) else []
    return {
        "engine": "cflow v2",
        "workflow": str(state.get("workflow") or ""),
        "run": str(state.get("run_id") or ""),
        "status": str(state.get("status") or ""),
        "active": nodes,
        "tools": V2_TOOLS,
        "abort": V2_ABORT,
    }


def _where(run: Dict[str, Any]) -> str:
    if run.get("step"):
        return f"at step {run['step']!r}"
    if run.get("active"):
        return f"active: {', '.join(run['active'][:3])}"
    return f"status {run.get('status')!r}"


def describe(run: Dict[str, Any]) -> str:
    """One sentence naming the run and how it is driven."""
    return (f"this session drives a {run['engine']} run of {run['workflow']!r} "
            f"({run['run']}, {_where(run)}); drive it with {run['tools']}")


def idle_note(run: Dict[str, Any]) -> str:
    """The note an idle ``status`` of the other engine gives instead of its
    "start one" advice."""
    return (f"{describe(run)}. Do not start a run with this engine's tools: one "
            f"session holds one live run")


def start_refusal(run: Dict[str, Any], workflow: str) -> str:
    """Why a ``start`` of ``workflow`` is refused while ``run`` is live."""
    return (f"not started: {describe(run)}. One session holds one live run, so "
            f"{workflow!r} is not started beside it (force does not apply across "
            f"engines). Continue that run; if it is the wrong run, ask a person to "
            f"end it ({run['abort']}) first")
