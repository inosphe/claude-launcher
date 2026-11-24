"""Definition-update checks for live cflow v2 runs (claunch-f1og0).

A run's chart is fixed at start, so a definition edited on disk never reached
a live run: only the next round picked it up (``runtime._next_round_chart``).
That leaves an operator unable to land a new permission gate, a new step or a
changed capability set in a run that will sit where it is for hours.

The check is deliberately NOT a poll. A workflow definition rarely changes, and
reading every live run's chart on a clock costs the daemon a compile per run
per tick for a fact that is almost always "nothing changed". So the sweep runs
once per daemon start, over the sessions that can still act on the answer
(``running``, ``hold``, ``paused``) and only those whose slot holds a live run.
Its verdicts live in this process's memory; a person applying an update
refreshes the one entry; anything the sweep did not measure reads as unknown,
which shows nothing rather than a stale claim.

The verdict itself is :func:`runtime.definition_check`; this module decides
which sessions to ask about, and keeps what they answered.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Dict, Optional, Tuple

from ..cflow2 import runtime

log = logging.getLogger(__name__)

#: How long the startup sweep waits for the fleet restore before giving up.
#: The on_startup handlers run BEFORE ``__main__`` restores the fleet, so a
#: sweep that does not wait sees an empty manager and reports nothing --
#: ``sim_api.start_sweep`` waits the same way for the same reason
#: (claunch-qg3x9, claunch-esmr3).
BOOT_WAIT_S = 600.0

#: The session categories whose runs a person can still act on. ``hold`` and
#: ``paused`` are exited records with a resume path, so their runs are live on
#: disk and will move again; ``killed``/``failed``/``archived`` will not.
CATEGORIES = ("running", "hold", "paused")

_lock = threading.Lock()
#: (cwd, scope) -> the last verdict for that slot.
_VERDICTS: Dict[Tuple[str, str], Dict[str, Any]] = {}


def _key(cwd: str, scope: str) -> Tuple[str, str]:
    """The cache key for a slot, with the scope as the run layer names it.

    Callers arrive with either spelling: the sweep and the rail pass the
    store's own ``st.scope`` (``s15@main``), while an HTTP caller may post a
    bare session name (``s15``), which the store qualifies on its way in. Keyed
    raw, those two would be different entries -- the sweep's verdict would be
    invisible to the page that asks for it, and an apply would leave the old
    entry standing. Same slot, one key.
    """
    raw = str(scope)
    from ..cflow2 import store as store_mod

    try:
        scope = store_mod.normalize_scope(raw)
    except Exception:  # noqa: BLE001 - an unusable name still deserves a key
        scope = raw
    try:
        cwd = str(store_mod.resolve_cwd(str(cwd)))
    except Exception:  # noqa: BLE001
        pass
    return (str(cwd), str(scope))


def verdict(cwd: str, scope: str) -> Optional[Dict[str, Any]]:
    """The verdict this process last measured for a slot, or ``None``."""
    with _lock:
        found = _VERDICTS.get(_key(cwd, scope))
        return dict(found) if found is not None else None


def remember(cwd: str, scope: str, found: Optional[Dict[str, Any]]) -> None:
    with _lock:
        if found is None:
            _VERDICTS.pop(_key(cwd, scope), None)
        else:
            _VERDICTS[_key(cwd, scope)] = dict(found)


def forget(cwd: str, scope: str) -> None:
    remember(cwd, scope, None)


def clear() -> None:
    with _lock:
        _VERDICTS.clear()


def check(cwd: str, scope: str) -> Dict[str, Any]:
    """Measure one slot and keep the verdict."""
    try:
        found = runtime.definition_check(cwd=cwd, scope=scope)
    except Exception as exc:  # noqa: BLE001 - one bad slot must not stop the sweep
        log.warning("cflow2 definition check failed for %s in %s: %s", scope, cwd, exc)
        found = {"state": "unreadable", "reason": str(exc)}
    remember(cwd, scope, found)
    return found


def _category(session: Any) -> str:
    from . import session as session_mod

    try:
        return session_mod.session_category(session)
    except Exception:  # noqa: BLE001
        return ""


def sweep(manager: Any) -> Dict[str, Any]:
    """Check every eligible session's slot once. Returns a summary.

    A session is eligible when it is in :data:`CATEGORIES` and its own slot
    holds a live run (``runtime.LIVE_STATUSES``). Everything else is skipped
    without reading a chart.
    """
    checked, skipped, failed = [], [], []
    for sess in manager.list():
        if _category(sess) not in CATEGORIES:
            continue
        name = getattr(getattr(sess, "sdef", None), "name", "") or ""
        cwd = getattr(getattr(sess, "sdef", None), "cwd", "") or ""
        if not name or not cwd:
            continue
        try:
            st = runtime.RunStore(cwd, name)
            if not st.exists():
                continue
            state = st.load_state()
            if state.get("status") not in runtime.LIVE_STATUSES:
                continue
            found = check(str(st.cwd), st.scope)
        except Exception as exc:  # noqa: BLE001
            failed.append({"session": name, "error": str(exc)})
            continue
        if found.get("state") in ("differs", "mismatch"):
            checked.append({"session": name, "scope": found.get("scope"),
                            "workflow": found.get("workflow"),
                            "state": found.get("state"),
                            "problems": len(found.get("problems") or [])})
        else:
            skipped.append(name)
    out = {"eligible": len(checked) + len(skipped), "needs_update": checked,
           "unchanged": len(skipped), "failed": failed}
    log.info("cflow2 definition sweep: %d run(s) need a definition update, "
             "%d unchanged, %d failed", len(checked), len(skipped), len(failed))
    return out


async def start_sweep(app: Any) -> None:
    """``on_startup`` handler: wait for the fleet restore, then sweep once."""
    async def run() -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + BOOT_WAIT_S
        while (app.get("boot") or {}).get("phase", "ready") != "ready":
            if loop.time() >= deadline:
                log.warning("cflow2 definition sweep: boot still restoring after %ss; "
                            "skipping this start's sweep", int(BOOT_WAIT_S))
                return
            await asyncio.sleep(0.2)
        try:
            await asyncio.to_thread(sweep, app["manager"])
        except Exception:  # noqa: BLE001
            log.exception("cflow2 definition sweep failed")

    app["cflow2_definition_sweep"] = asyncio.get_running_loop().create_task(
        run(), name="cflow2-definition-sweep")


def install(app: Any) -> None:
    app.on_startup.append(start_sweep)
