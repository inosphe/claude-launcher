"""Watch other sessions' cflow runs (``claunch-ijg51.1``).

Two halves, one record:

- **read** — ``runs`` answers "where is each run now" by reading the slots
  through :mod:..cflow_watch, and with ``since`` it answers "what moved since
  this cursor" as well. Read-only, allowed for a target in the caller's
  subtree or one it is connected to in the mesh (design D1).
- **subscribe** — a subscription is one row in the watcher's own
  ``loops.json`` (``"watch"`` beside ``"loops"``): ``{target, kinds, cursor,
  since}``. :meth:`WatchBoard.tick`, run by the daemon clock, reads each
  watched run from its cursor and types one compressed fyi block into the
  watcher. The cursor is saved only when the queue reports the block was
  actually delivered (``on_done``), not when it accepted it — acceptance is
  not a delivery receipt — and ``subscriptions`` can always backfill from the
  stored cursor, so a lost block is recoverable rather than gone.

Delivery goes through ``Session.queue_delivery`` — the same deferred queue QA
answers and cflow notices use, which waits for a free terminal. It is
deliberately not the mesh send path: mesh mail is addressed and accounted
(``owed``); a watch line is a status signal, and its durable copy is the
journal the watcher can always pull again with ``runs``.

A slot is read only when its files moved (``cflow_watch.token``): a watch
pass over idle runs costs a stat per run, not a checkpoint decode, and a tick
whose events all fell outside ``kinds`` still stores the cursor it read to.

**A gate that closes is a line too** (claunch-xznwr). Every row keeps the owed
set it last read (``owed_items``); an item that is gone on the next read is
announced as ``gate closed: <item> -- <how>``, ``how`` read from the journal
stretch the cursor stepped over (an answer, a pick, an ask timeout, an
enclosing ``timeout`` that cancelled the wait). The set is on disk with the
cursor, so a gate that closed while the daemon was down is announced on the
first tick after it comes back.

**A parent watches its children without asking** (claunch-xznwr, the
th-1a6429 stall: the parent was told the child's gate opened, posted it to the
person, went idle, and the gate timed out with nobody told). Each tick keeps
one ``auto: "child"`` row per child ``flow_gates`` would list (a live child, or
a held one whose run still waits -- :func:`.thread_gates.children_of`) and
drops it when the child is gone -- after one last read when the row still
held owed items, so a child that ends on the tick its gate closes is still
heard. An auto row carries no ``kinds`` and no
opening lines -- the run event clock already says a child's gate opened
(``cflow_clock.child_gate_block``) -- only the ``gate closed`` line. It does
not count against :data:`MAX_SUBSCRIPTIONS`; an explicit ``subscribe`` to the
same child replaces it. ``daemon.cflow_child_gate_close`` (default on, read
live) turns the auto rows off.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import logging
import time
from typing import Dict, List, Optional, Set, Tuple

from aiohttp import web

from .. import cflow_watch as watch_core
from .. import store as cfg_store
from ..cflow2 import store as v2_store
from . import loops, pools, periodic_stats
from . import delivery_strategy
from .session import delivery_wake

log = logging.getLogger(__name__)

#: How often the board reads watched journals. The v2 journal is written by
#: the run's own commits, so ten seconds keeps a gate/report well inside the
#: pace a person can read; the per-watcher block carries everything that
#: moved in between, so a slower cadence costs latency, not events.
INTERVAL = 10.0
#: How long the daemon's shutdown waits for the subscription writes still
#: queued on the store thread (:func:`pools.cflow_watch_store`).
FLUSH_TIMEOUT = 5.0

#: Subscriptions per watcher, and watched rows per delivery. Both exist so one
#: watcher cannot turn the daemon into a broadcast amplifier.
MAX_SUBSCRIPTIONS = 16
MAX_TARGETS_PER_TICK = 8

#: ``auto`` value of the rows this board keeps for a watcher's children.
AUTO_CHILD = "child"

#: The daemon key that turns the auto rows off (``store.DAEMON_DEFAULTS``).
CHILD_GATE_CLOSE_KEY = "cflow_child_gate_close"

#: How many closure descriptions one ``gate closed`` line carries at most.
MAX_HOW = 3

#: A child made at most this many seconds before its auto row is read from its
#: run's first settled person gate, not from where the journal stands: a gate
#: that opened and closed between the child's spawn and the parent's first
#: tick is otherwise never told (claunch-xznwr.1). An older child -- the
#: first board after an upgrade meets children that ran for hours -- starts
#: where it stands, so its history is not replayed into the parent.
FRESH_CHILD_SECONDS = 300.0


class WatchError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _scope_for(manager, target: str) -> Tuple[str, str]:
    """``(cwd, scope)`` of the run ``target`` drives, in its own directory.

    The v2 scope carries the daemon id (``<session>@<daemon>``); the v1 slot
    is keyed by the bare session name. A side run (``+stack``) and a nested
    delegation run (``~d1``) belong to the main run and are never the thing a
    watcher subscribed to.
    """
    session = manager.get(target)
    cwd = str(getattr(session.sdef, "cwd", "") or "")
    if not cwd:
        raise WatchError(f"{target} has no working directory")
    for scope in v2_store.list_scopes(cwd):
        if v2_store.side_of(scope) or "~" in scope:
            continue
        if v2_store.session_of(scope) == target:
            return cwd, scope
    return cwd, target


def _owed_now(cwd: str, scope: str, read: dict) -> List[str]:
    """The owed set a person sees for this run.

    v2 reads the rail's own answer (``cflow2_web.rail_entry``) -- the list the
    child-gate notice and the dashboard card are built from, so the line that
    says a gate closed names the item the line that said it opened named. The
    core reading's list is the fallback (v1, or a rail that cannot read the
    slot).
    """
    owed = list(read.get("owed") or [])
    try:
        from . import cflow2_web

        entry = cflow2_web.rail_entry(cwd, scope)
    except Exception:  # noqa: BLE001 - the core list still answers
        return owed
    if entry and entry.get("run") and entry.get("run") == read.get("run"):
        return [str(x) for x in entry.get("owed") or []]
    return owed


#: How a gate is said to have closed when its child left the tree with it
#: owed and the journal named nothing (claunch-xznwr review).
LEFT_TREE = "the child left the tree (exited or moved away) with it still open"


def _closed_lines(target: str, before: List[str], after: List[str],
                  closures: List[str], ended: bool, *, left: bool = False) -> List[str]:
    gone = [item for item in before if item not in after]
    if not gone:
        return []
    if closures:
        how = "; ".join(closures[-MAX_HOW:])
    elif ended:
        how = "the run ended"
    elif left:
        how = LEFT_TREE
    else:
        how = "not in the journal stretch read (read `runs` for the run's position)"
    return [f"{target} gate closed: {item} -- {how}" for item in gone]


def _with_settled(row: dict, cwd: str, scope: str, run: str) -> dict:
    """``row`` set to tell, on its first read, the gates that came and went.

    The settled gates join the owed set and the cursor steps back to the
    first one's opening, so the ordinary read diffs them out of the owed set
    and names how each closed from the journal stretch it reads
    (:func:`_closed_lines`). The token is cleared: the run may not move again
    before the next tick, and the token shortcut would then skip that read.
    """
    try:
        found = watch_core.v2_settled_gates(cwd, scope)
    except Exception:  # noqa: BLE001 - the row still tells later closures
        return row
    if not found or not found.get("gates") or str(found.get("run") or "") != run:
        return row
    owed = list(row.get("owed_items") or [])
    for _index, item in found["gates"]:
        if item not in owed:
            owed.append(item)
    first = found["gates"][0][0]
    return {**row, "owed_items": owed, "cursor": f"{run}:{first}", "token": ""}


class WatchBoard:
    """Subscriptions and their delivery. One per daemon."""

    def __init__(self, manager, mesh=None, *, interval: float = INTERVAL) -> None:
        self.manager = manager
        self.mesh = mesh
        self.interval = interval
        self._task: Optional[asyncio.Task] = None
        #: Targets whose block the queue accepted but has not delivered yet.
        #: Their cursor must not move and they must not be re-read, or the same
        #: events would be queued again behind the first block.
        self._inflight: Dict[str, Set[str]] = {}
        #: Where each watcher's next read starts, so a watcher with more
        #: moving rows than :data:`MAX_TARGETS_PER_TICK` reads all of them in
        #: turn instead of the first eight for ever.
        self._start: Dict[str, int] = {}
        #: Whether the subscription writes run on the store thread. Off until
        #: :meth:`start` (the daemon's startup): a test that drives the board
        #: directly still sees the file right after the call that changed it.
        self._serial = False

    # -- store -------------------------------------------------------------
    # Every change of a watcher's rows is a read, a change and a write of its
    # ledger. They all run on one thread (pools.cflow_watch_store), in the
    # order they were asked for: off the loop, so a slow disk does not stall
    # it, and on one thread, so a tick never writes back rows it read before
    # a subscribe or a settled delivery changed them (claunch-lrt95.6.1).
    async def _store(self, func, *args, **kwargs):
        if not self._serial:
            return func(*args, **kwargs)
        return await pools.on(pools.cflow_watch_store(), func, *args, **kwargs)

    def _store_later(self, func, *args) -> None:
        """Queue ``func`` on the store thread without waiting for it."""
        if not self._serial:
            func(*args)
            return

        def job() -> None:
            try:
                func(*args)
            except Exception:  # noqa: BLE001 - a failed save is a retry
                log.exception("cflow watch: store job %s failed",
                              getattr(func, "__name__", func))

        pools.cflow_watch_store().submit(job)

    async def flush(self, timeout: float = FLUSH_TIMEOUT) -> bool:
        """Wait until every write queued before this call is on disk."""
        if not self._serial:
            return True
        try:
            await asyncio.wait_for(
                pools.on(pools.cflow_watch_store(), lambda: None), timeout)
        except asyncio.TimeoutError:
            log.warning("cflow watch: store flush timed out after %.1fs", timeout)
            return False
        return True

    # -- auto rows ---------------------------------------------------------
    def _child_rows_enabled(self) -> bool:
        try:
            return bool(cfg_store.daemon_config().get(CHILD_GATE_CLOSE_KEY, True))
        except Exception:  # noqa: BLE001 - an unreadable config keeps the default
            return True

    def _children(self, watcher: str) -> Dict[str, str]:
        from . import thread_gates

        return thread_gates.children_of(self.manager, watcher)

    def sync_auto(self, watcher: str, rows: List[dict], *,
                  enabled: bool = True) -> List[dict]:
        """``rows`` with the auto child rows brought in line with the tree.

        A new auto row starts at the child's current cursor with its current
        owed set, so a gate already open when the row is made is announced
        when it closes, not when it opened. A child made within
        :data:`FRESH_CHILD_SECONDS` also carries the person gates its run
        already opened and closed (:func:`_with_settled`): between the spawn
        and this tick there was no row to remember them (claunch-xznwr.1).

        A child that leaves the tree (a one-shot child that ended exits and
        drops out of ``children_of``) while its row still holds owed items is
        not dropped at once: the row is marked ``retire`` and read one last
        time, so the parent hears the gate close -- that line is the only
        word the parent gets of a child that finished normally. The row goes
        once that last read is delivered (``drop``).
        """
        children = self._children(watcher) if enabled else {}
        kept: List[dict] = []
        have: Set[str] = set()
        for row in rows:
            target = str(row.get("target") or "")
            if row.get("auto") == AUTO_CHILD and target not in children:
                if not enabled or not row.get("owed_items"):
                    continue
                if not row.get("retire"):
                    row = {**row, "retire": True}
            elif row.get("retire"):
                row = {k: v for k, v in row.items() if k != "retire"}
            kept.append(row)
            have.add(target)
        for child, cwd in sorted(children.items()):
            if child in have or child == watcher:
                continue
            try:
                cwd, scope = _scope_for(self.manager, child)
                found = watch_core.slot(cwd, scope) or {}
            except Exception:  # noqa: BLE001 - the next tick tries again
                continue
            read = {"owed": found.get("owed") or [], "run": found.get("run")}
            row = {
                "target": child,
                "auto": AUTO_CHILD,
                "kinds": [],
                "cursor": found.get("cursor") or "",
                "since": time.time(),
                "token": watch_core.token(cwd, scope),
                "owed_items": _owed_now(cwd, scope, read) if found else [],
            }
            if found and self._fresh(child):
                row = _with_settled(row, cwd, scope, str(found.get("run") or ""))
            kept.append(row)
        return kept

    def _fresh(self, child: str) -> bool:
        """Whether ``child`` was made within :data:`FRESH_CHILD_SECONDS`.

        A session with no readable ``created_at`` is not fresh: replaying a
        run nothing dates is the flood this window exists to prevent.
        """
        try:
            stamp = getattr(self.manager.get(child), "created_at", None)
        except Exception:  # noqa: BLE001 - a session that is gone is not fresh
            return False
        if not stamp:
            return False
        try:
            made = datetime.datetime.fromisoformat(str(stamp)).timestamp()
        except ValueError:
            return False
        return time.time() - made <= FRESH_CHILD_SECONDS

    # -- permissions -----------------------------------------------------
    def may_watch(self, watcher: str, target: str) -> bool:
        def descendant(name: str) -> bool:
            return name in self.manager.descendants(watcher)

        def connected(name: str) -> bool:
            if self.mesh is None:
                return False
            for meta in self.mesh.meshes_for_session(watcher):
                mesh = self.mesh.get(meta["mesh"])
                if mesh is None:
                    continue
                if mesh.connected(watcher, name):
                    return True
            return False

        return watch_core.may_watch(descendant, connected, target, watcher)

    # -- record ----------------------------------------------------------
    def subscriptions(self, watcher: str, *, backfill: bool = False) -> List[dict]:
        """The rows, and with ``backfill`` what each one's next delivery carries.

        Backfill does not move the stored cursor: it shows the watcher what it
        has not been delivered yet, and the tick still delivers it (or the
        watcher unsubscribes if it already has what it needs).
        """
        rows = loops.watch_rows(watcher)
        if not backfill:
            return rows
        out: List[dict] = []
        for row in rows:
            try:
                cwd, scope = _scope_for(self.manager, str(row.get("target") or ""))
                found = watch_core.reading(cwd, scope, str(row.get("cursor") or ""),
                                           row.get("kinds"))
            except Exception as exc:  # noqa: BLE001 - one unreadable row
                out.append({**row, "events": [], "error": str(exc)})
                continue
            out.append({
                **row,
                "cursor": found["cursor"],
                "status": found["status"],
                "events": found["events"],
                "present": found["present"],
            })
        return out

    def _save(self, watcher: str, rows: List[dict]) -> None:
        loops.save_watch(watcher, [r for r in rows if not r.get("drop")])

    def subscribe(self, watcher: str, target: str,
                  kinds=None) -> dict:
        if not self.may_watch(watcher, target):
            raise WatchError(
                f"{watcher} may not watch {target}: only a session in its "
                "subtree, or one it is connected to in the mesh",
                status=403,
            )
        rows = [r for r in self.subscriptions(watcher) if r.get("target") != target]
        explicit = [r for r in rows if not r.get("auto")]
        if len(explicit) >= MAX_SUBSCRIPTIONS:
            raise WatchError(
                f"{watcher} already watches {len(explicit)} runs (max {MAX_SUBSCRIPTIONS})",
                status=409,
            )
        cwd, scope = _scope_for(self.manager, target)
        found = watch_core.slot(cwd, scope)
        row = {
            "target": target,
            "kinds": list(kinds) if kinds else list(watch_core.DEFAULT_KINDS),
            "cursor": (found or {}).get("cursor") or "",
            "since": time.time(),
            "token": watch_core.token(cwd, scope),
            "owed_items": _owed_now(cwd, scope, found) if found else [],
        }
        rows.append(row)
        self._save(watcher, rows)
        return row

    def unsubscribe(self, watcher: str, target: str) -> bool:
        rows = self.subscriptions(watcher)
        kept = [r for r in rows if r.get("target") != target]
        if len(kept) == len(rows):
            return False
        self._save(watcher, kept)
        inflight = self._inflight.get(watcher)
        if inflight is not None:
            inflight.discard(target)
        return True

    # -- read ------------------------------------------------------------
    def runs(self, watcher: str, targets: List[str], since: Optional[str] = None) -> dict:
        """Where each target's run stands, and with ``since`` what it did after."""
        out, refused = [], []
        for target in targets:
            if not self.may_watch(watcher, target):
                refused.append({"session": target, "reason": "not in your subtree or mesh"})
                continue
            try:
                cwd, scope = _scope_for(self.manager, target)
                found = watch_core.slot(cwd, scope)
                if found is None:
                    refused.append({"session": target, "reason": "no live cflow run"})
                    continue
                if since:
                    read = watch_core.reading(cwd, scope, since)
                    found = {**found, "events": read["events"], "cursor": read["cursor"]}
            except Exception as exc:  # noqa: BLE001 - one unreadable run
                refused.append({"session": target, "reason": str(exc)})
                continue
            out.append(found)
        return {"runs": out, "refused": refused}

    # -- delivery --------------------------------------------------------
    def _lines(self, watcher: str, rows: List[dict]) -> Tuple[List[str], List[dict], Set[str]]:
        """What moved, the rows to store, and the targets whose line is in them.

        The cursor is always taken from the read, even when every event fell
        outside ``kinds``: dropping it made a quiet run re-read its whole
        checkpoint on every tick. A row whose files did not change since the
        last read is not read again at all.

        At most :data:`MAX_TARGETS_PER_TICK` rows are *read* per tick; a row
        the token shortcut skips costs a stat and does not count. The pass
        starts where the last one stopped, so a watcher with more moving rows
        than the ceiling reads every one of them in turn (before claunch-xznwr
        the ceiling counted every row it passed, and the ninth row on was
        never read).

        An auto row (:data:`AUTO_CHILD`) says only that a gate closed. Its
        opening reaches the parent as the child-gate notice; its run's end and
        its session's exit are left to an explicit subscription (the run event
        clock does not tell a parent of a one-shot child that ended normally).
        """
        lines: List[str] = []
        sent: Set[str] = set()
        inflight = self._inflight.get(watcher) or set()
        out: List[Optional[dict]] = [None] * len(rows)
        start = self._start.get(watcher, 0) % len(rows) if rows else 0
        order = list(range(start, len(rows))) + list(range(0, start))
        reads = 0
        next_start = start
        for index in order:
            row = rows[index]
            target = str(row.get("target") or "")
            auto = row.get("auto") == AUTO_CHILD
            retire = auto and bool(row.get("retire"))
            if reads >= MAX_TARGETS_PER_TICK or target in inflight:
                out[index] = row
                continue
            try:
                cwd, scope = _scope_for(self.manager, target)
                watched = self.manager.get(target)
            except Exception as exc:  # noqa: BLE001 - the session is gone
                if retire:
                    lines.extend(_closed_lines(
                        target, [str(x) for x in row.get("owed_items") or []], [],
                        [], False, left=True))
                    sent.add(target)
                    out[index] = {**row, "owed_items": [], "drop": True}
                elif not row.get("missing") and not auto:
                    lines.append(
                        f"{target} is gone: the session no longer exists — its run "
                        f"stopped without reporting ({type(exc).__name__})"
                    )
                    sent.add(target)
                    out[index] = {**row, "missing": True, "cursor": row.get("cursor") or ""}
                else:
                    out[index] = row
                continue

            # A session's exit is not a file change: it has to be seen before
            # the token shortcut, or a run that stopped moving would never
            # report that the session behind it went away.
            if getattr(watched, "exited", False) and not auto:
                if not row.get("exited"):
                    lines.append(
                        f"{target} session exited: it stopped without finishing its run "
                        "(read `runs` for where the run stands)"
                    )
                    sent.add(target)
                    out[index] = {**row, "exited": True}
                else:
                    out[index] = row
                continue
            if row.get("exited"):
                row = {**row, "exited": False}

            token = watch_core.token(cwd, scope)
            if (not retire and row.get("token") and row.get("token") == token
                    and row.get("cursor") and not row.get("more")):
                if row.get("missing"):
                    row = {**row, "missing": False}
                out[index] = row
                continue

            reads += 1
            next_start = (index + 1) % len(rows)
            read = watch_core.reading(cwd, scope, str(row.get("cursor") or ""),
                                      row.get("kinds"))
            new_row = {**row, "cursor": read["cursor"], "token": read["token"],
                       "missing": False,
                       "more": len(read["events"]) >= watch_core.BATCH_LIMIT}
            before = [str(x) for x in row.get("owed_items") or []]
            if not read["present"]:
                closed = _closed_lines(target, before, [], [], True)
                if closed:
                    lines.extend(closed)
                    sent.add(target)
                new_row["owed_items"] = []
                if row.get("ended") != "gone" and not auto:
                    lines.append(f"{target} run is gone: the slot holds no live run")
                    sent.add(target)
                new_row["ended"] = "gone"
                if retire:
                    new_row["drop"] = True
                out[index] = new_row
                continue
            if not auto:
                for event in read["events"]:
                    detail = f" {event['detail']}" if event.get("detail") else ""
                    at = event.get("at") or ""
                    lines.append(f"{target} [{at}] {event.get('event')}{detail}")
                if read["events"]:
                    sent.add(target)
                if len(read["events"]) >= watch_core.BATCH_LIMIT:
                    lines.append(f"{target} (more events pending; the next tick carries them)")

            owed_items = _owed_now(cwd, scope, read)
            ended = read["status"] in watch_core.TERMINAL_STATUSES
            # A retiring row's child is out of the tree: whatever it still
            # owes is no longer the parent's to wait on, so it is all told.
            closed = _closed_lines(target, before, [] if retire else owed_items,
                                   list(read.get("closures") or []), ended,
                                   left=retire)
            if closed:
                lines.extend(closed)
                sent.add(target)
            new_row["owed_items"] = [] if retire else owed_items
            if retire:
                new_row["drop"] = True
                out[index] = new_row
                continue

            # A gate the journal never names: v1 records no event on entering
            # a gate, and v2 approvals live in state. The owed signature moves
            # when a person becomes owed, so watch that.
            owed = "; ".join(read["owed"])
            if owed and owed != (row.get("owed") or ""):
                if not auto:
                    lines.append(f"{target} gate: {owed}")
                    sent.add(target)
                new_row["owed"] = owed
            elif not owed:
                new_row["owed"] = ""

            if ended and row.get("ended") != read["run"]:
                if not auto:
                    lines.append(
                        f"{target} run ended: run {read['run']} status {read['status']}"
                    )
                    sent.add(target)
                new_row["ended"] = read["run"]
            new_row["exited"] = False
            out[index] = new_row
        self._start[watcher] = next_start
        updated = [r if r is not None else rows[i] for i, r in enumerate(out)]
        return lines, updated, sent

    def _settle(self, watcher: str, updated: List[dict], sent: Set[str],
                delivered: bool) -> None:
        """Store what the delivery proved; keep the rest for the next tick.

        Only the rows whose line was in the block are taken from ``updated``;
        every other row is read back as it stands now, because a tick may have
        advanced it while this block was waiting for a terminal.
        """
        self._inflight.get(watcher, set()).difference_update(sent)
        self._store_later(self._settle_rows, watcher, updated, sent, delivered)

    def _settle_rows(self, watcher: str, updated: List[dict], sent: Set[str],
                     delivered: bool) -> None:
        fresh = {r.get("target"): r for r in updated}
        kept = []
        for row in self.subscriptions(watcher):
            target = row.get("target")
            candidate = fresh.get(target)
            if candidate is None:
                kept.append(row)
            elif target in sent:
                kept.append(candidate if delivered else row)
            else:
                kept.append(candidate)
        self._save(watcher, kept)
        if not delivered:
            log.info("cflow watch: delivery to %r not confirmed; cursor kept", watcher)

    def _merge_changed(self, watcher: str, rows: List[dict],
                       updated: List[dict]) -> List[dict]:
        """The stored rows with only what this tick changed taken from ``updated``.

        ``_lines`` runs off the loop (it walks run directories), so a delivery
        settled meanwhile may have advanced a row this tick read before it;
        saving ``updated`` whole would move that cursor back. A row this tick
        did not change keeps its stored value."""
        changed = {u.get("target"): u for r, u in zip(rows, updated) if u != r}
        return [changed.get(r.get("target"), r) for r in self.subscriptions(watcher)]

    def _save_changed(self, watcher: str, rows: List[dict],
                      updated: List[dict]) -> None:
        self._save(watcher, self._merge_changed(watcher, rows, updated))

    def _refresh(self, watcher: str, enabled: bool) -> List[dict]:
        """The stored rows with the auto rows in line with the tree, saved
        when that changed them. One store job, so nothing lands in between."""
        stored = self.subscriptions(watcher)
        try:
            rows = self.sync_auto(watcher, stored, enabled=enabled)
        except Exception:  # noqa: BLE001 - explicit rows still deliver
            log.exception("cflow watch: auto rows for %r failed", watcher)
            rows = stored
        if rows != stored:
            self._save(watcher, rows)
        return rows

    @periodic_stats.measured(periodic_stats.CFLOW_WATCH_TICK)
    async def tick(self) -> None:
        """One pass: deliver what moved, advance the cursors that landed.

        The run reads (``_lines``: ``list_scopes``' stat walk, the journal
        checkpoint digest) and the config read run on the background pool. On
        the loop thread they waited on the disk: 30-90 s of the loop stalls on
        2026-11-17 were these frames (claunch-6oxg6)."""
        enabled = await pools.background(self._child_rows_enabled)
        for session in list(self.manager.list()):
            watcher = session.sdef.name
            if getattr(session, "exited", False):
                continue
            rows = await self._store(self._refresh, watcher, enabled)
            if not rows:
                continue
            lines, updated, sent = await pools.background(self._lines, watcher, rows)
            if not lines:
                if updated != rows:
                    await self._store(self._save_changed, watcher, rows, updated)
                continue
            block = watch_core.compose_block(watcher, lines)
            # What the lines are, for a ``cflow_watch`` entry of mode attach
            # (claunch-2ybw3.7): its immediate_on (gate, ended by default)
            # sends the block now, anything else waits for the next delivery.
            events = watch_core.line_events(lines)
            # A held session stores the block in its durable wake queue, which
            # has no completion callback of its own: acceptance is the promise.
            restore = getattr(session, "message_restore_pending", None)
            restoring = bool(callable(restore) and restore(watcher))
            held = bool(getattr(session, "held_at", None)) or restoring
            settled = sent
            if held:
                try:
                    with delivery_wake("cflow"):
                        accepted = session.queue_delivery(block)
                except Exception:  # noqa: BLE001
                    log.exception("cflow watch delivery to %r failed", watcher)
                    accepted = False
                if accepted:
                    await self._store(self._save_changed, watcher, rows, updated)
                else:
                    log.info("cflow watch: wake queue refused %r; cursor kept", watcher)
                await asyncio.sleep(0)
                continue

            def done(ok: bool, watcher: str = watcher, updated: List[dict] = updated,
                     sent: Set[str] = settled) -> None:
                try:
                    self._settle(watcher, updated, sent, ok)
                except Exception:  # noqa: BLE001 - a failed save is a retry
                    log.exception("cflow watch: settling %r failed", watcher)

            try:
                self._inflight.setdefault(watcher, set()).update(sent)
                with delivery_wake("cflow"), delivery_strategy.delivery_context(
                        notice_events=events):
                    accepted = session.queue_delivery(block, on_done=done)
            except TypeError:
                # A double (tests) or an older session object without the
                # callback: the return value is all we get.
                self._inflight.get(watcher, set()).difference_update(sent)
                with delivery_wake("cflow"), delivery_strategy.delivery_context(
                        notice_events=events):
                    accepted = session.queue_delivery(block)
                done(bool(accepted))
            except Exception:  # noqa: BLE001 - a failed delivery is a debt
                log.exception("cflow watch delivery to %r failed", watcher)
                self._inflight.get(watcher, set()).difference_update(sent)
                accepted = False
            if not accepted:
                self._inflight.get(watcher, set()).difference_update(sent)
                log.info("cflow watch: delivery to %r not accepted; cursor kept", watcher)
            await asyncio.sleep(0)

    def start(self) -> None:
        self._serial = True
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def shutdown(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await self.flush()

    async def _run(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.interval)
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("cflow watch tick failed")

    # -- HTTP ------------------------------------------------------------
    # The handlers reach this board through ``app["cflow_watch"]`` (set by the
    # daemon's main) so this module never imports ``daemon.api`` — that module
    # imports this one to register the routes.
    async def h_runs(self, request: web.Request) -> web.Response:
        watcher = _session(request)
        if not watcher:
            return _error(400, "session is required (this session's name)")
        targets = [t.strip() for t in str(request.query.get("targets") or "").split(",") if t.strip()]
        if not targets:
            targets = [
                row.get("target") for row in self.subscriptions(watcher) if row.get("target")
            ]
        if not targets:
            return _error(400, "targets is required when nothing is subscribed")
        since = str(request.query.get("since") or "").strip() or None
        return web.json_response(
            await asyncio.to_thread(self.runs, watcher, targets, since)
        )

    def find_cwds(self, clock=None) -> List[str]:
        """The directories an id lookup reads: the cflow2 clock's set (live
        sessions' directories and those of sessionless runs it drives), or the
        live sessions' directories when the clock is absent."""
        if clock is not None:
            try:
                return list(clock.cwds())
            except Exception:  # noqa: BLE001 - fall back to the sessions
                log.exception("cflow watch: the cflow2 clock could not list its directories")
        out: List[str] = []
        try:
            sessions = self.manager.list()
        except Exception:  # noqa: BLE001
            return out
        for session in sessions:
            if getattr(session, "exited", True):
                continue
            cwd = str(getattr(getattr(session, "sdef", None), "cwd", "") or "")
            if cwd and cwd not in out:
                out.append(cwd)
        return out

    def find(self, query: str, clock=None) -> dict:
        """The runs of this daemon that ``query`` (a claunch run id or a gds6
        run id) names -- :func:`..cflow_watch.find_runs` over
        :meth:`find_cwds`. Open to every caller: the point of an id lookup is
        a caller that does not know the session (claunch-ovb96, plan
        decision d-access)."""
        return watch_core.find_runs(self.find_cwds(clock), query)

    async def h_find(self, request: web.Request) -> web.Response:
        query = str(request.query.get("q") or "").strip()
        if not query:
            return _error(400, "q is required: a claunch run id or a gds6 run id (run.<id>)")
        clock = request.app.get("cflow2_clock")
        # Off the loop: the lookup reads run files (claunch-3gvfu).
        return web.json_response(await asyncio.to_thread(self.find, query, clock))

    async def h_subscriptions(self, request: web.Request) -> web.Response:
        watcher = _session(request)
        if not watcher:
            return _error(400, "session is required")
        backfill = str(request.query.get("backfill") or "1").strip() not in ("0", "false", "no")
        rows = await asyncio.to_thread(self.subscriptions, watcher, backfill=backfill)
        return web.json_response({"subscriptions": rows})

    async def h_subscribe(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        watcher = str(body.get("session") or "")
        target = str(body.get("target") or "")
        kinds = body.get("kinds")
        if not watcher or not target:
            return _error(400, "session and target are required")
        if kinds is not None and not isinstance(kinds, list):
            return _error(400, "kinds must be a list of event names")
        try:
            row = await self._store(self.subscribe, watcher, target, kinds)
        except WatchError as exc:
            return _error(exc.status, str(exc))
        except Exception as exc:  # noqa: BLE001
            return _error(400, str(exc))
        return web.json_response({"subscription": row})

    async def h_unsubscribe(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        watcher = str(body.get("session") or "")
        target = str(body.get("target") or "")
        if not watcher or not target:
            return _error(400, "session and target are required")
        removed = await self._store(self.unsubscribe, watcher, target)
        return web.json_response({"removed": removed})


def _error(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


def _session(request: web.Request) -> str:
    return str(request.query.get("session") or "").strip()
