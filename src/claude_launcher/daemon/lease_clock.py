"""The lock clock: queued leases' timers and notices (claunch-0fm1r.1).

The pure registry (:class:`.mesh_ops.LeaseRegistry`) decides who holds and
who waits and returns what changed as events. This module is the daemon
side, on the mesh authority only:

- every ``LEASE_TICK`` seconds it advances each mesh's registry
  (:meth:`LeaseRegistry.tick`) with a liveness check for bound targets, and
  hands the keys of members whose session ended on this daemon to
  :meth:`LeaseRegistry.holder_gone`;
- it turns events into notices typed into the sessions concerned through
  ``app["plan_outbox"]`` and, for a stall nobody settled, a user card in a
  thread (``threads.post`` naming ``@user``) -- the same two paths
  ``hold_until_clock`` uses, no new transport;
- it shapes lease answers for agents (:func:`describe`): ``state``,
  ``position``, ``token``, ``expires_in`` and ``next``, one sentence saying
  what to do now.

A notice for a member on another daemon is not sent (cross-daemon relay is
stage 5 of claunch-0fm1r); it is kept in :attr:`LeaseClock.undelivered` and
shown on the lock screen.

The feature as a whole is called 동기화 도구 (sync primitives); one lease is a
잠금 (lock) -- the wording the notices use (th-0b77e4 m-9bd4bddb).
"""

from __future__ import annotations

import asyncio
import collections
import logging
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import mesh_ops

log = logging.getLogger(__name__)

#: Seconds between passes.
LEASE_TICK = 15.0
#: How many undelivered notices are kept for the lock screen.
UNDELIVERED_KEEP = 200


def _mins(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds < 90:
        return f"{int(round(seconds))}초"
    return f"{int(round(seconds / 60))}분"


def _cmd(op: str, key: str, extra: str = "") -> str:
    return f"lease op={op} key={key}{(' ' + extra) if extra else ''}"


# --------------------------------------------------------------------------- #
# answers
# --------------------------------------------------------------------------- #
def describe(result: dict, op: str, key: str, *, now: Optional[float] = None) -> dict:
    """Add ``state``, ``token``, ``expires_in``, ``position`` and ``next`` to a
    lease answer so an agent can act on it without reading the rest."""
    now = time.time() if now is None else now
    out = dict(result)
    lease = out.get("lease") if isinstance(out.get("lease"), dict) else None
    if op == "acquire" and out.get("queued"):
        waiter = out.get("waiter") or {}
        out["state"] = "queued"
        out["position"] = waiter.get("position")
        out["wait_until"] = waiter.get("wait_until")
        held_by = waiter.get("held_by")
        out["next"] = (
            f"대기열 {waiter.get('position')}번째입니다"
            + (f"(보유자 {held_by})" if held_by else "")
            + ". 획득하면 이 터미널에 [claunch lock] 알림이 옵니다. 그때까지 이 키가 "
            f"필요한 작업은 시작하지 마세요. 기다리지 않으려면 {_cmd('release', key)}."
        )
        return out
    if out.get("ok") is False and out.get("stale"):
        out["state"] = "stale"
        out["next"] = (
            "이 token은 더 이상 이 키의 현재 획득이 아닙니다. 이 token으로 한 작업을 "
            f"이어 가지 말고, 필요하면 {_cmd('acquire', key, 'wait=true')}로 다시 잡으세요."
        )
        return out
    if out.get("ok") is False and out.get("held_by"):
        held = lease or {}
        out["state"] = held.get("state") or "held"
        out["next"] = (
            f"{out['held_by']}가 보유 중입니다"
            + (f"({_mins(float(held['expires_at']) - now)} 뒤 만료)"
               if held.get("expires_at") and out["state"] == "held" else "")
            + f". 줄을 서려면 {_cmd('acquire', key, 'wait=true')}."
        )
        return out
    if op == "check":
        out["state"] = out.get("state")
        out["next"] = (
            "유효합니다. 이 token으로 작업을 이어 가도 됩니다." if out.get("valid")
            else "유효하지 않습니다. 이 token으로 한 작업을 멈추세요."
        )
        return out
    if op in ("release", "force_release"):
        if out.get("released"):
            out["state"] = "free" if not out.get("granted_to") else "handed_on"
            out["next"] = (
                f"놓았습니다. 다음 보유자는 {out['granted_to']}입니다."
                if out.get("granted_to") else "놓았습니다. 대기자는 없습니다."
            )
        elif out.get("left_queue"):
            out["state"] = "left_queue"
            out["next"] = "대기열에서 빠졌습니다."
        else:
            out["state"] = "free"
            out["next"] = "보유하고 있지 않았습니다. 할 일은 없습니다."
        return out
    if lease is not None and op in ("acquire", "renew"):
        out["state"] = lease.get("state") or "held"
        out["token"] = lease.get("token")
        out["expires_in"] = int(max(0.0, float(lease["expires_at"]) - now))
        out["on_expire"] = lease.get("on_expire")
        out["next"] = (
            f"보유 중입니다(token {lease.get('token')}, {_mins(out['expires_in'])} 뒤 만료). "
            f"오래 걸리면 만료 전에 {_cmd('renew', key)}, 끝나면 {_cmd('release', key)}."
        )
    return out


# --------------------------------------------------------------------------- #
# notices
# --------------------------------------------------------------------------- #
def notices(mesh: str, ev: dict, *, arbiter: str = "") -> List[Tuple[str, str]]:
    """``(handle, text)`` for every member an event concerns.

    ``arbiter`` is the holder's parent handle (the one who settles a stall);
    empty when the holder has none in the mesh."""
    kind, key, holder = ev["event"], ev["key"], ev.get("holder") or ""
    lease = ev.get("lease") or {}
    head = f"[claunch lock] {mesh}: {key}"
    out: List[Tuple[str, str]] = []
    if kind == "granted":
        exp = float(lease.get("expires_at") or 0) - float(lease.get("acquired_at") or 0)
        out.append((holder, (
            f"{head} 를 이제 보유합니다(token {lease.get('token')}, {_mins(exp)} 뒤 만료"
            + (f", {_mins(lease['waited'])} 기다림" if lease.get("waited") else "")
            + f"). 작업을 시작하세요. 끝나면 {_cmd('release', key)}, "
            f"오래 걸리면 만료 전에 {_cmd('renew', key)}."
        )))
    elif kind == "wait_timeout":
        held_by = ev.get("held_by")
        out.append((holder, (
            f"{head} 대기 시간이 끝나 대기열에서 빠졌습니다"
            + (f"(보유자 {held_by})" if held_by else "")
            + f". 다음 할 일: 아직 필요하면 {_cmd('acquire', key, 'wait=true')}로 다시 줄을 "
            "서거나, 보유자에게 언제 끝나는지 물어보세요."
        )))
    elif kind == "expiring":
        out.append((holder, (
            f"{head} 잠금이 {_mins(ev.get('seconds_left') or 0)} 뒤 만료됩니다"
            f"(token {lease.get('token')}). 계속 쓰면 {_cmd('renew', key)}, "
            f"끝났으면 {_cmd('release', key)}."
        )))
    elif kind == "expired":
        why = ev.get("reason") or "ttl"
        if why == "holder session ended":
            text = f"{head} 보유 세션이 끝나 잠금을 놓았습니다."
        elif why == "bound target gone":
            text = f"{head} 연결된 프로세스(또는 window 그랜트)가 끝나 잠금을 놓았습니다."
        elif ev.get("unanswered"):
            text = (f"{head} 만료 10분 전 알림에 응답이 없어 잠금이 만료되었습니다"
                    f"(token {lease.get('token')}).")
        else:
            text = f"{head} 잠금이 만료되었습니다(token {lease.get('token')})."
        text += (f" 다음 할 일: 이 token으로 하던 작업을 멈추고, 아직 필요하면 "
                 f"{_cmd('acquire', key, 'wait=true')}로 다시 잡으세요.")
        out.append((holder, text))
    elif kind == "forced":
        by = ev.get("by") or "?"
        out.append((holder, (
            f"{head} 잠금을 {by}가 강제로 해제했습니다"
            + (f"(사유: {ev['reason']})" if ev.get("reason") else "")
            + ". 다음 할 일: 이 token으로 하던 작업을 멈추세요."
        )))
    elif kind in ("stalled", "stall_escalate"):
        bind = lease.get("bind") or {}
        target = (f"window 그랜트 {bind['window_grant']}" if bind.get("window_grant")
                  else f"pid {bind.get('pid')}") + f"@{bind.get('machine')}"
        alive = lease.get("alive")
        seen = ("살아 있음" if alive is True else "생존 미확인(다른 머신)"
                if alive is None else "종료")
        why = ("보유 세션이 끝났지만" if ev.get("reason") == "holder session ended"
               else "잠금이 만료됐지만")
        body = (f"{head} {why} 연결된 {target}({seen})이 아직 끝나지 않아 다음 대기자에게 "
                f"넘기지 않고 멈춤(stalled) 상태로 둡니다. 보유자 {holder}")
        waiters = ev.get("waiters") or []
        if kind == "stalled":
            out.append((holder, body + (
                f". 다음 할 일: 아직 쓰는 중이면 {_cmd('renew', key)}, "
                f"끝났으면 {_cmd('release', key)}."
            )))
            for w in waiters:
                out.append((w, body + ". 다음 할 일: 기다리세요. 정리되면 획득 알림이 옵니다."))
            if arbiter:
                out.append((arbiter, body + (
                    f". 중재자인 당신이 판단하세요: 그 작업이 끝났으면 "
                    f"{_cmd('force_release', key, 'reason=...')}, 아직 진행 중이면 "
                    "그대로 두세요."
                )))
    return out


def user_card_text(mesh: str, ev: dict) -> str:
    """The user card for a stall nobody settled (``stall_escalate``)."""
    key, holder = ev["key"], ev.get("holder") or ""
    lease = ev.get("lease") or {}
    return (
        f"claunch-daemon: 잠금 {key}(메시 {mesh})이 10분 넘게 멈춤(stalled) 상태입니다.\n"
        f"보유자 {holder}의 잠금이 만료됐지만 연결된 작업이 끝났는지 확인되지 않았습니다"
        f"(token {lease.get('token')}).\n"
        f"작업이 끝났으면 `claunch lock force-release {key} --mesh {mesh} --reason ...`로 "
        "넘기고, 진행 중이면 그대로 두세요."
    )


# --------------------------------------------------------------------------- #
# the clock
# --------------------------------------------------------------------------- #
class LeaseClock:
    """Advance every authority-side registry and deliver its events."""

    def __init__(
        self, mesh_manager: Any, *, deliver: Callable[[str, str, str, str], bool],
        card: Optional[Callable[[str, str, str], bool]] = None,
        session_ended: Optional[Callable[[str], bool]] = None,
        alive: Optional[Callable[[dict], Optional[bool]]] = None,
        interval: float = LEASE_TICK,
    ) -> None:
        self.mm = mesh_manager
        #: ``deliver(session, key, kind, text)`` -> sent?
        self.deliver = deliver
        #: ``card(session, ref, text)`` -> posted? (the user card)
        self.card = card
        #: ``session_ended(session)`` -> the session's process is gone
        self.session_ended = session_ended or (lambda s: False)
        self.alive = alive
        self.interval = interval
        self.undelivered: collections.deque = collections.deque(maxlen=UNDELIVERED_KEEP)
        self._seq = 0
        self._task: Optional[asyncio.Task] = None

    # -- delivery --------------------------------------------------------- #
    def _member_session(self, mesh, handle: str) -> Optional[str]:
        member = mesh.members.get(handle)
        if member is None or not member.session:
            return None
        if not self.mm.is_local_member(mesh, member):
            return None
        return member.session

    def arbiter(self, mesh, holder: str) -> str:
        try:
            facts = self.mm._member_facts(mesh, [holder])
        except Exception:  # noqa: BLE001 -- a double without lineage
            return ""
        got = facts.get(holder)
        return (got.parent or "") if got is not None else ""

    def dispatch(self, mesh, events: List[dict]) -> List[dict]:
        """Deliver ``events`` of ``mesh``; returns what was not delivered."""
        missed = []
        for ev in events:
            if ev["event"] == "queued":
                continue  # the caller's own answer says it
            if ev["event"] == "stall_escalate":
                self._escalate(mesh, ev)
                continue
            arb = self.arbiter(mesh, ev.get("holder") or "") if ev["event"] == "stalled" else ""
            for handle, text in notices(mesh.name, ev, arbiter=arb):
                self._seq += 1
                session = self._member_session(mesh, handle)
                key = (f"lock:{mesh.name}:{ev['key']}:{ev['event']}:"
                       f"{(ev.get('lease') or {}).get('token')}:{handle}:{self._seq}")
                ok = False
                if session is not None:
                    try:
                        ok = bool(self.deliver(session, key, "lock", text))
                    except Exception:  # noqa: BLE001 -- a notice never fails the pass
                        log.warning("lock notice to %s failed", session, exc_info=True)
                if not ok:
                    row = {"mesh": mesh.name, "to": handle, "event": ev["event"],
                           "key": ev["key"], "text": text, "at": time.time(),
                           "why": "remote member (relay is stage 5)" if session is None
                           else "delivery failed"}
                    self.undelivered.append(row)
                    missed.append(row)
        return missed

    def _escalate(self, mesh, ev: dict) -> None:
        """A stall the arbiter did not settle: a user card."""
        text = user_card_text(mesh.name, ev)
        holder = ev.get("holder") or ""
        owner = (self._member_session(mesh, holder)
                 or self._member_session(mesh, self.arbiter(mesh, holder)))
        ok = False
        if owner is not None and self.card is not None:
            ref = f"lock-stall:{mesh.name}:{ev['key']}:{(ev.get('lease') or {}).get('token')}"
            try:
                ok = bool(self.card(owner, ref, text))
            except Exception:  # noqa: BLE001
                log.warning("lock stall card failed", exc_info=True)
        if not ok:
            self.undelivered.append({"mesh": mesh.name, "to": "user", "event": ev["event"],
                                     "key": ev["key"], "text": text, "at": time.time(),
                                     "why": "no local session to hold the card"})

    # -- the pass --------------------------------------------------------- #
    def authority_meshes(self) -> List[Any]:
        return [m for m in list(self.mm._meshes.values()) if not m.primary]

    def tick_mesh(self, mesh, now: Optional[float] = None) -> List[dict]:
        """One pass over one mesh: ended sessions, then the timers."""
        reg = mesh.leases
        now = time.time() if now is None else now
        handles = {l["holder"] for l in reg.list(now=now)}
        for row in reg.table(now=now):
            handles.update(w["holder"] for w in row["waiters"])
        for handle in sorted(handles):
            session = self._member_session(mesh, handle)
            member = mesh.members.get(handle)
            gone = (member is None) or (session is not None and self.session_ended(session))
            if gone:
                reg.holder_gone(handle, self.alive, now=now)
        events = reg.tick(now=now, alive=self.alive)
        if events:
            self.mm._persist_leases(mesh)
            self.dispatch(mesh, events)
        return events

    def tick_all(self, now: Optional[float] = None) -> int:
        n = 0
        for mesh in self.authority_meshes():
            try:
                n += len(self.tick_mesh(mesh, now))
            except Exception:  # noqa: BLE001 -- one mesh never stops the rest
                log.warning("lock clock: mesh %s failed", mesh.name, exc_info=True)
        return n

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            self.tick_all()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.ensure_future(self._loop())

    async def shutdown(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass


def make_alive(mesh_manager: Any, window: Any = None) -> Callable[[dict], Optional[bool]]:
    """``alive(bind)`` for this daemon: True / False for a target on this
    machine, None (cannot tell) for one on another."""
    from . import window as window_mod

    def alive(bind: dict) -> Optional[bool]:
        if not bind:
            return None
        here = {mesh_manager.machine or ""} | {
            m.me for m in list(mesh_manager._meshes.values()) if getattr(m, "me", "")
        }
        here.discard("")
        if bind.get("machine") not in here:
            return None
        grant = bind.get("window_grant")
        if grant:
            if window is None:
                return None
            try:
                holders = window.status().get("holders") or []
            except Exception:  # noqa: BLE001
                return None
            return any(h.get("grant_id") == grant for h in holders)
        pid = bind.get("pid")
        if pid is None:
            return None
        if not window_mod.pid_alive(int(pid)):
            return False
        recorded = bind.get("pid_start")
        if recorded not in (None, ""):
            now_start = window_mod.pid_start(int(pid))
            if now_start is not None and str(now_start) != str(recorded):
                return False  # the pid now names another process
        return True

    return alive


def install(app: Any, mesh_manager: Any) -> LeaseClock:
    """Build the clock for this daemon and hook it as the registry's sink
    (started by the caller)."""
    manager = app["manager"]

    def deliver(session: str, key: str, kind: str, text: str) -> bool:
        outbox = app.get("plan_outbox")
        if outbox is None:
            return False
        outbox.send(key, session, kind, lambda: text)
        return True

    def card(session: str, ref: str, text: str) -> bool:
        from ..threads import store as thread_store

        threads = app.get("threads")
        if threads is None:
            return False
        if threads.by_ref(session, ref) is not None:
            return True
        tid = threads.open(session, session, "잠금 멈춤 알림")["thread"]["id"]
        threads.post(session, tid, f"@{thread_store.USER} {text}", ref=ref)
        return True

    def session_ended(session: str) -> bool:
        try:
            s = manager.get(session)
        except Exception:  # noqa: BLE001 -- not held here any more
            return True
        return bool(getattr(s, "exited", False))

    clock = LeaseClock(
        mesh_manager, deliver=deliver, card=card, session_ended=session_ended,
        alive=make_alive(mesh_manager, app.get("window")),
    )
    mesh_manager.lease_sink = clock.dispatch
    mesh_manager.lease_alive = clock.alive
    app["lease_clock"] = clock
    return clock


# --------------------------------------------------------------------------- #
# the lock screen (GET /api/locks)
# --------------------------------------------------------------------------- #
#: The columns of a lock row, in screen order.
LOCK_COLUMNS = ("key", "mesh", "owner", "holder", "acquired_at", "expires_in",
                "waiters", "on_expire", "state", "alive", "renewed_at", "token")

MULTI_MESH_WARNING = (
    "같은 키를 여러 메시에서 동시에 보유하고 있습니다: {key} ({where}). 잠금 표는 메시마다 "
    "따로 있어서 서로 막지 못합니다. 같은 물리 자원이면 한 메시에서만 잡으세요."
)


def lock_rows(mesh: str, table: List[dict], *, now: Optional[float] = None) -> List[dict]:
    """One mesh's ``LeaseRegistry.table()`` as screen rows (:data:`LOCK_COLUMNS`)."""
    now = time.time() if now is None else now
    rows = []
    for t in table:
        lease = t.get("lease") or {}
        rows.append({
            "key": t["key"],
            "mesh": mesh,
            "owner": t.get("owner") or "",
            "holder": lease.get("holder"),
            "note": lease.get("note") or "",
            "acquired_at": lease.get("acquired_at"),
            "expires_in": (int(max(0.0, float(lease["expires_at"]) - now))
                           if lease.get("expires_at") else None),
            "waiters": [{"holder": w["holder"], "position": w["position"],
                         "queued_at": w.get("queued_at"), "wait_until": w.get("wait_until")}
                        for w in t.get("waiters") or []],
            "on_expire": lease.get("on_expire"),
            "state": lease.get("state") or ("free" if not lease else "held"),
            "alive": lease.get("alive"),
            "bind": lease.get("bind"),
            "renewed_at": lease.get("renewed_at"),
            "token": lease.get("token") or t.get("token"),
        })
    return rows


def multi_mesh_warnings(rows: List[dict]) -> List[str]:
    """A warning per key held in more than one mesh at once."""
    by_key: Dict[str, List[str]] = {}
    for r in rows:
        if r.get("holder"):
            by_key.setdefault(r["key"], []).append(f"{r['mesh']}:{r['holder']}")
    return [MULTI_MESH_WARNING.format(key=k, where=", ".join(v))
            for k, v in sorted(by_key.items()) if len(v) > 1]


def locks_view(per_mesh: Dict[str, dict], *, window_holders: Optional[List[dict]] = None,
               undelivered: Optional[List[dict]] = None, key: str = "",
               now: Optional[float] = None) -> dict:
    """The lock screen: every mesh's rows (``per_mesh[name]`` is a
    ``lease_by_user(name, "table")`` answer or ``{"error": ...}``), the
    multi-mesh warnings, the window holders, and undelivered notices.
    ``key`` narrows to one key (one row per mesh that has it)."""
    rows: List[dict] = []
    errors = []
    for name in sorted(per_mesh):
        got = per_mesh[name] or {}
        if got.get("error") and not got.get("rows"):
            errors.append({"mesh": name, "error": got["error"]})
            continue
        rows.extend(lock_rows(name, got.get("rows") or [], now=now))
    if key:
        rows = [r for r in rows if r["key"] == key]
    windows = [{
        "grant_id": h.get("grant_id"), "session": h.get("session"),
        "cls": h.get("cls"), "label": h.get("label"),
        "pid": h.get("pid"), "acquired_at": h.get("acquired_at"),
    } for h in (window_holders or [])]
    return {
        "columns": list(LOCK_COLUMNS),
        "locks": rows,
        "warnings": multi_mesh_warnings(rows),
        "errors": errors,
        "window": {"holders": windows},
        "undelivered": [u for u in (undelivered or []) if not key or u.get("key") == key],
    }
