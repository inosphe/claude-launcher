"""The link card status clock (claunch-qssy1).

A gds6 page link card that waits on a person's answer is read from gds6's
status API (:func:`thread_link_cards.read_states`) every pass, one batched
read per workspace. A changed status is written to the card
(``data.link_card.state``) so the pane shows it; when the status becomes
``answered`` or ``gone`` the posting session and the card's
``waiting_session`` get one line each (``impl.44b7e02213e3 답함:
extend-front-point``), once, and the card is no longer read. A card in a
closed thread is not read, and one older than ``link_card_give_up`` is marked
given up and not read again.

Settings (``daemon.*``, read every pass): ``link_card_clock`` (default on),
``link_card_interval`` seconds between passes (bounded to
[:data:`MIN_INTERVAL`, :data:`MAX_INTERVAL`]), ``link_card_give_up`` seconds a
card is read for (bounded to [:data:`MIN_GIVE_UP`, :data:`MAX_GIVE_UP`]).

A pass logs nothing on its own: an unreachable gds6 or an unknown card is the
ordinary case while a workspace's server is down or has no such screen, and
the card stays as it was. Only a pass that raises is logged.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from .. import store as cfg_store
from .. import thread_link_cards as tlc

log = logging.getLogger("claunch.daemon.link_card_clock")

TICK = 60.0
#: Seconds after the daemon start before the first pass and the server table
#: warm-up (claunch-5ms4g): after session restore has had the machine.
INITIAL = 25.0
MIN_INTERVAL = 15.0
MAX_INTERVAL = 3600.0
GIVE_UP = 7 * 86400.0
MIN_GIVE_UP = 3600.0
MAX_GIVE_UP = 30 * 86400.0
#: Seconds between two rechecks of the same card (claunch-qssy1.2): a
#: person's button, so presses closer than this are refused, not queued.
RECHECK_GAP = 10.0


def _bounded(raw: Any, default: float, low: float, high: float) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if value != value:  # NaN
        return default
    return min(high, max(low, value))


def config(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cfg = cfg_store.daemon_config() if cfg is None else cfg
    return {"enabled": bool(cfg.get("link_card_clock", True)),
            "interval": _bounded(cfg.get("link_card_interval", TICK), TICK, MIN_INTERVAL, MAX_INTERVAL),
            "give_up": _bounded(cfg.get("link_card_give_up", GIVE_UP), GIVE_UP, MIN_GIVE_UP, MAX_GIVE_UP)}


def _age(at: str, now: float) -> float:
    try:
        t = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return now - t.timestamp()
    except ValueError:
        return 0.0


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class Clock:
    """``threads`` is the thread store (``open_link_cards``,
    ``set_link_state``); ``server_for(ws)`` names the workspace's server or
    None; ``read(server, ws, routes)`` is :func:`thread_link_cards.read_states`;
    ``notify(session, key, text)`` hands one line to a live session and
    answers whether it did. ``warm()`` runs once after the initial delay,
    whether or not the clock is enabled: it starts building the gds6 server
    table in the background so the first link card posted after a restart
    does not wait for it (claunch-5ms4g); the delay keeps its board reads
    out of the way of session restore."""

    def __init__(self, *, threads: Any, server_for: Callable[[str], Optional[str]],
                 read: Callable[[str, str, List[str]], Dict[str, dict]],
                 notify: Callable[[str, str, str], bool],
                 cfg: Optional[Dict[str, Any]] = None, clock: Callable[[], float] = time.time,
                 initial: float = INITIAL, warm: Optional[Callable[[], Any]] = None) -> None:
        self.threads, self.server_for, self.read, self.notify = threads, server_for, read, notify
        self.warm = warm
        self.cfg, self.clock, self.initial = cfg, clock, initial
        self.task: Optional[asyncio.Task] = None
        self.last: Optional[Dict[str, Any]] = None
        self.rechecked: Dict[str, float] = {}

    def start(self) -> None:
        if self.task is None:
            self.task = asyncio.get_running_loop().create_task(self._run(), name="link-card-clock")

    async def shutdown(self) -> None:
        task, self.task = self.task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _run(self) -> None:
        if self.initial > 0:
            await asyncio.sleep(self.initial)
        if self.warm is not None:
            try:
                await asyncio.to_thread(self.warm)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 -- the post waits for a cold table instead
                log.warning("link card: warming the gds6 server table failed: %s", exc)
        while True:
            conf = config(self.cfg)
            if conf["enabled"]:
                try:
                    self.last = await asyncio.to_thread(self.pass_once, conf)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 -- one bad pass must not end the clock
                    log.exception("link card pass failed")
            await asyncio.sleep(conf["interval"])

    def pass_once(self, conf: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        conf = conf or config(self.cfg)
        now = self.clock()
        record: Dict[str, Any] = {"at": now, "read": 0, "changed": 0, "notified": 0, "gave_up": 0,
                                  "unreachable": []}
        by_ws: Dict[str, List[dict]] = {}
        for row in self.threads.open_link_cards():
            card = row["card"]
            if _age(row["at"], now) > conf["give_up"]:
                state = dict(card.get("state") or {})
                state.update({"gave_up": True, "gave_up_at": _now_iso()})
                self.threads.set_link_state(row["seq"], state)
                record["gave_up"] += 1
                continue
            by_ws.setdefault(str(card.get("workspace") or ""), []).append(row)
        for ws, rows in by_ws.items():
            server = self.server_for(ws)
            if not server:
                continue
            routes = list(dict.fromkeys(str(r["card"].get("path") or "") for r in rows))
            got: Dict[str, dict] = {}
            for i in range(0, len(routes), tlc.BATCH):
                try:
                    got.update(self.read(server, ws, routes[i:i + tlc.BATCH]))
                except Exception:  # noqa: BLE001 -- gds6 down: the cards stay as they are
                    record["unreachable"].append(ws)
                    break
            record["read"] += len(rows)
            for row in rows:
                state = got.get(str(row["card"].get("path") or ""))
                if state is not None:
                    self._apply(row, state, record)
        return record

    def claim_recheck(self, key: str) -> float:
        """A person's recheck of card ``key`` (claunch-qssy1.2): 0.0 when it
        may go now (and the press is recorded), else the seconds until it
        may. Called on the event loop, so two presses cannot both pass."""
        now = self.clock()
        last = self.rechecked.get(key)
        if last is not None and 0 <= now - last < RECHECK_GAP:
            return RECHECK_GAP - (now - last)
        self.rechecked = {k: t for k, t in self.rechecked.items() if 0 <= now - t < RECHECK_GAP}
        self.rechecked[key] = now
        return 0.0

    def check_one(self, row: dict, server: str) -> Dict[str, Any]:
        """Read one card's status now (claunch-qssy1.2) and record it as a
        pass would: a new status is written, and ``answered``/``gone`` sends
        the same one-time notice. A final or given-up card is read too; a
        given-up card that is still waiting stays given up, so the next pass
        does not mark it again. ``{result: changed|unchanged|unknown}``, or
        ``{result: unreachable, why}`` when gds6 did not answer (the card is
        left as it was)."""
        card = row["card"]
        ws, route = str(card.get("workspace") or ""), str(card.get("path") or "")
        try:
            got = self.read(server, ws, [route])
        except Exception as exc:  # noqa: BLE001 -- the person is told; the card stays
            return {"result": "unreachable", "why": str(exc)}
        state = got.get(route)
        if state is None:
            return {"result": "unknown"}
        old = card.get("state") if isinstance(card.get("state"), dict) else {}
        if old.get("gave_up") and state.get("status") not in ("answered", "gone"):
            state = {**state, "gave_up": True, **({"gave_up_at": old["gave_up_at"]} if old.get("gave_up_at") else {})}
        record: Dict[str, Any] = {"changed": 0, "notified": 0}
        self._apply(row, state, record)
        return {"result": "changed" if record["changed"] else "unchanged", "notified": record["notified"]}

    def _apply(self, row: dict, state: dict, record: Dict[str, Any]) -> None:
        card = row["card"]
        old = card.get("state") if isinstance(card.get("state"), dict) else {}
        same = {k: v for k, v in old.items() if k not in ("checked_at", "notified")}
        if same == state:
            return
        new = {**state, "checked_at": _now_iso()}
        if old.get("status") in ("answered", "gone"):
            # Already final: only a recheck reads such a card (claunch-qssy1.2),
            # and its notice went out when it became final. The new status
            # is recorded; nobody is told again (s1433-bl's review).
            if "notified" in old:
                new["notified"] = old["notified"]
        elif state["status"] in ("answered", "gone"):
            text = tlc.notice_text(card, state, row["thread"])
            told = []
            for session in dict.fromkeys(x for x in (row.get("poster"), card.get("waiting_session")) if x):
                key = f"link-card:{row['id'] or row['seq']}:{session}"
                try:
                    if self.notify(session, key, text):
                        told.append(session)
                except Exception:  # noqa: BLE001 -- a notice never fails the pass
                    pass
            new["notified"] = told
            record["notified"] += len(told)
        self.threads.set_link_state(row["seq"], new)
        record["changed"] += 1


def install(app) -> "Clock":
    """The clock for this daemon (started by the caller)."""
    from .. import thread_link_cards
    from ..threads import store as thread_store
    from . import paths

    def threads():
        held = app.get("threads")
        return held if held is not None else thread_store.ThreadStore(paths.threads_db())

    class _Threads:
        def open_link_cards(self):
            return threads().open_link_cards()

        def set_link_state(self, seq, state):
            return threads().set_link_state(seq, state)

    def server_for(ws: str) -> Optional[str]:
        server, _why = thread_link_cards.server_for(ws, 0.0)
        return server

    def notify(session: str, key: str, text: str) -> bool:
        manager = app.get("manager")
        outbox = app.get("plan_outbox")
        if manager is None or outbox is None:
            return False
        try:
            if getattr(manager.get(session), "exited", False):
                return False
        except Exception:  # noqa: BLE001 -- not a session of this daemon
            return False
        outbox.send(key, session, "link-card", lambda: text)
        return True

    clock = Clock(threads=_Threads(), server_for=server_for,
                  read=lambda server, ws, routes: thread_link_cards.read_states(server, ws, routes),
                  notify=notify, warm=thread_link_cards.warm)
    app["link_card_clock"] = clock
    return clock
