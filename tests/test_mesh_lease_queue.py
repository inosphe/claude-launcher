"""Queued leases, fencing tokens and expiry policies (claunch-0fm1r.1).

A. registry (pure, no mesh)
   A1 a second acquirer with wait=True queues; release grants it (event)
   A2 a waiter asking again keeps its place; FIFO order holds
   A3 stall key: expiry while the bound target lives -> stalled, not handed on;
      the target seen gone -> next waiter
   A4 a bound target on another machine (alive -> None) keeps the key stalled
   A5 stale tokens are refused by renew / release / check
   A6 session end: waiters leave the queue; release keys handed on now; stall
      keys handed on only when unbound or the target is gone
   A7 waiting times out; the warning fires once 10 minutes before expiry; a
      stall nobody settles escalates once
   A8 the old flat leases.json still loads; queues and tokens survive a dump
   A9 defaults: ue-heavy@* stalls, other keys release; owner from '@<machine>';
      TTL and wait are capped at 3600 s
"""

from __future__ import annotations

import json

import pytest

from claude_launcher.daemon import mesh_ops
from claude_launcher.daemon.mesh_ops import (
    LeaseHeld,
    LeaseRegistry,
    OpsError,
    StaleToken,
)

UE = "ue-heavy@yusanghyun-D09"
BIND = {"machine": "yusanghyun-D09", "pid": 4242, "pid_start": "t0"}


def kinds(events):
    return [(e["event"], e["holder"]) for e in events]


# --------------------------------------------------------------------------- #
# A1 / A2 queue
# --------------------------------------------------------------------------- #
def test_waiter_is_granted_on_release():
    reg = LeaseRegistry()
    a = reg.acquire("integration:milestone/sz-m1", "w1", ttl=600, now=0)
    assert a["token"] == 1 and a["state"] == "held"
    q = reg.acquire("integration:milestone/sz-m1", "sched", wait=True, now=5)
    assert q["state"] == "queued" and q["position"] == 1 and q["held_by"] == "w1"
    reg.drain_events()
    out = reg.release("integration:milestone/sz-m1", "w1", now=10)
    assert out["released"] is True and out["granted_to"] == "sched"
    events = reg.drain_events()
    assert kinds(events) == [("granted", "sched")]
    lease = reg.get("integration:milestone/sz-m1", now=11)
    assert lease["holder"] == "sched" and lease["token"] == 2
    assert lease["waited"] == 5


def test_no_wait_keeps_the_old_refusal():
    reg = LeaseRegistry()
    reg.acquire("k", "a", now=0)
    with pytest.raises(LeaseHeld) as exc:
        reg.acquire("k", "b", now=1)
    assert exc.value.lease["holder"] == "a"
    assert reg.waiters("k", now=1) == []


def test_queue_is_fifo_and_a_repeat_keeps_its_place():
    reg = LeaseRegistry()
    reg.acquire("k", "a", now=0)
    reg.acquire("k", "b", wait=True, now=1)
    reg.acquire("k", "c", wait=True, now=2)
    again = reg.acquire("k", "b", wait=True, now=3)
    assert again["position"] == 1 and again["already"] is True
    assert [w["holder"] for w in reg.waiters("k", now=3)] == ["b", "c"]
    reg.release("k", "a", now=4)
    assert reg.get("k", now=4)["holder"] == "b"
    # a waiter that releases leaves the queue
    assert reg.release("k", "c", now=5)["left_queue"] is True
    reg.release("k", "b", now=6)
    assert reg.get("k", now=6) is None


def test_expired_release_lease_goes_to_the_first_waiter_not_a_newcomer():
    reg = LeaseRegistry()
    reg.acquire("k", "a", ttl=10, now=0)
    reg.acquire("k", "b", wait=True, now=1)
    # 'c' arrives after the expiry but before any tick ran
    with pytest.raises(LeaseHeld) as exc:
        reg.acquire("k", "c", now=20)
    assert exc.value.lease["holder"] == "b"
    events = reg.drain_events()
    assert ("expired", "a") in kinds(events) and ("granted", "b") in kinds(events)


# --------------------------------------------------------------------------- #
# A3 / A4 stall
# --------------------------------------------------------------------------- #
def test_stall_key_is_not_handed_on_while_its_process_lives():
    reg = LeaseRegistry()
    reg.acquire(UE, "w1", ttl=60, bind=BIND, now=0)
    reg.acquire(UE, "sched", wait=True, now=1)
    reg.drain_events()
    events = reg.tick(now=61, alive=lambda b: True)
    assert kinds(events) == [("stalled", "w1")]
    assert events[0]["waiters"] == ["sched"]
    lease = reg.get(UE, now=62)
    assert lease["holder"] == "w1" and lease["state"] == "stalled"
    with pytest.raises(LeaseHeld):
        reg.acquire(UE, "other", now=62)
    # still alive: nothing more happens
    assert reg.tick(now=90, alive=lambda b: True) == []
    # the process is seen gone: the waiter gets the key
    events = reg.tick(now=120, alive=lambda b: False)
    assert kinds(events) == [("expired", "w1"), ("granted", "sched")]
    assert reg.get(UE, now=121)["holder"] == "sched"


def test_stall_key_on_another_machine_stays_stalled():
    """The authority cannot see a process on another machine: cannot tell
    (None) keeps the key stalled, it never counts as dead."""
    reg = LeaseRegistry()
    remote = {"machine": "other-pc", "pid": 7}
    reg.acquire(UE, "w1", ttl=60, bind=remote, now=0)
    reg.acquire(UE, "sched", wait=True, now=1)
    events = reg.tick(now=61, alive=lambda b: None)
    assert ("stalled", "w1") in kinds(events)
    assert reg.get(UE, now=62)["alive"] is None
    assert reg.tick(now=500, alive=lambda b: None) == []
    assert reg.get(UE, now=501)["holder"] == "w1"


def test_stall_key_without_a_bind_is_handed_on_like_release():
    reg = LeaseRegistry()
    reg.acquire(UE, "w1", ttl=60, now=0)
    reg.acquire(UE, "sched", wait=True, now=1)
    events = reg.tick(now=61, alive=lambda b: True)
    assert kinds(events)[-1] == ("granted", "sched")


def test_holder_renewing_a_stalled_key_revives_it():
    reg = LeaseRegistry()
    reg.acquire(UE, "w1", ttl=60, bind=BIND, now=0)
    reg.tick(now=61, alive=lambda b: True)
    lease = reg.renew(UE, "w1", ttl=600, now=70)
    assert lease["state"] == "held" and lease["expires_at"] == 670
    assert kinds(reg.drain_events()) == [("revived", "w1")]


def test_force_release_by_the_arbiter_hands_the_key_on():
    reg = LeaseRegistry()
    reg.acquire(UE, "w1", ttl=60, bind=BIND, now=0)
    reg.acquire(UE, "sched", wait=True, now=1)
    reg.tick(now=61, alive=lambda b: True)
    out = reg.force_release(UE, "s1433", reason="build finished", now=70)
    assert out == {"key": UE, "released": True, "holder": "w1",
                   "forced_by": "s1433", "granted_to": "sched"}
    events = reg.drain_events()
    assert kinds(events) == [("forced", "w1"), ("granted", "sched")]
    assert events[0]["by"] == "s1433"


# --------------------------------------------------------------------------- #
# A5 tokens
# --------------------------------------------------------------------------- #
def test_stale_token_is_refused():
    reg = LeaseRegistry()
    old = reg.acquire("k", "a", ttl=10, now=0)["token"]
    reg.acquire("k", "a2", now=20)  # a's lease expired; a2 got token 2
    assert reg.check("k", old, now=21)["valid"] is False
    assert reg.check("k", 2, now=21) == {
        "key": "k", "token": 2, "valid": True, "current_token": 2,
        "holder": "a2", "state": "held",
    }
    # the same holder getting the key again gets a new token, and its old one
    # is refused
    reg.release("k", "a2", now=22)
    t3 = reg.acquire("k", "a2", now=23)["token"]
    assert t3 == 3
    with pytest.raises(StaleToken):
        reg.renew("k", "a2", token=2, now=24)
    with pytest.raises(StaleToken):
        reg.release("k", "a2", token=2, now=24)
    assert reg.renew("k", "a2", token=3, now=24)["token"] == 3
    assert reg.release("k", "a2", token=3, now=25)["released"] is True
    assert reg.check("k", 3, now=26) == {
        "key": "k", "token": 3, "valid": False, "current_token": None,
        "holder": None, "state": "free",
    }
    with pytest.raises(OpsError, match="token"):
        reg.check("k", "x")


def test_renewal_keeps_the_token():
    reg = LeaseRegistry()
    a = reg.acquire("k", "a", now=0)
    b = reg.acquire("k", "a", now=1)
    assert a["token"] == b["token"] == 1


# --------------------------------------------------------------------------- #
# A6 session end
# --------------------------------------------------------------------------- #
def test_ended_session_leaves_queues_and_hands_release_keys_on():
    reg = LeaseRegistry()
    reg.acquire("path:x", "w1", now=0)
    reg.acquire("path:x", "sched", wait=True, now=1)
    reg.acquire("path:y", "sched", now=0)
    reg.acquire("path:y", "w1", wait=True, now=1)
    reg.drain_events()
    dropped = reg.holder_gone("w1", now=5)
    assert dropped == ["path:x"]
    assert reg.get("path:x", now=5)["holder"] == "sched"
    assert reg.waiters("path:y", now=5) == []
    assert ("granted", "sched") in kinds(reg.drain_events())


def test_ended_session_stall_key_depends_on_the_bound_target():
    reg = LeaseRegistry()
    reg.acquire(UE, "w1", ttl=600, bind=BIND, now=0)
    reg.acquire(UE, "sched", wait=True, now=1)
    # the bound build still runs: the key stays, stalled, before its expiry
    assert reg.holder_gone("w1", alive=lambda b: True, now=5) == []
    lease = reg.get(UE, now=6)
    assert lease["state"] == "stalled" and lease["holder"] == "w1"
    # later the build is seen gone
    reg.tick(now=30, alive=lambda b: False)
    assert reg.get(UE, now=31)["holder"] == "sched"


def test_ended_session_stall_key_without_bind_or_dead_target_is_handed_on():
    reg = LeaseRegistry()
    reg.acquire(UE, "w1", ttl=600, now=0)
    reg.acquire(UE, "sched", wait=True, now=1)
    assert reg.holder_gone("w1", now=5) == [UE]
    reg2 = LeaseRegistry()
    reg2.acquire(UE, "w1", ttl=600, bind=BIND, now=0)
    assert reg2.holder_gone("w1", alive=lambda b: False, now=5) == [UE]


def test_release_all_follows_the_same_rule():
    reg = LeaseRegistry()
    reg.acquire("a", "w1", now=0)
    reg.acquire(UE, "w1", bind=BIND, now=0)
    assert reg.release_all("w1") == ["a"]
    assert reg.get(UE, now=1)["state"] == "stalled"


# --------------------------------------------------------------------------- #
# A7 timers
# --------------------------------------------------------------------------- #
def test_wait_times_out():
    reg = LeaseRegistry()
    reg.acquire("k", "a", ttl=3600, now=0)
    reg.acquire("k", "b", wait=True, wait_ttl=30, now=0)
    reg.drain_events()
    events = reg.tick(now=31)
    assert kinds(events) == [("wait_timeout", "b")]
    assert events[0]["held_by"] == "a"
    assert reg.waiters("k", now=31) == []


def test_expiry_warning_fires_once_and_unanswered_expiry_is_marked():
    reg = LeaseRegistry()
    reg.acquire("k", "a", ttl=3600, now=0)
    reg.drain_events()
    assert reg.tick(now=2000) == []
    events = reg.tick(now=3000)
    assert kinds(events) == [("expiring", "a")] and events[0]["seconds_left"] == 600
    assert reg.tick(now=3100) == []
    events = reg.tick(now=3600)
    assert kinds(events) == [("expired", "a")] and events[0]["unanswered"] is True
    # a renewal resets the warning
    reg.acquire("k", "a", ttl=3600, now=4000)
    reg.tick(now=7000)
    reg.renew("k", "a", ttl=3600, now=7100)
    reg.drain_events()
    assert kinds(reg.tick(now=10100)) == [("expiring", "a")]


def test_short_lease_gets_no_warning():
    reg = LeaseRegistry()
    reg.acquire("k", "a", ttl=300, now=0)
    reg.drain_events()
    assert reg.tick(now=100) == []


def test_unsettled_stall_escalates_once():
    reg = LeaseRegistry()
    reg.acquire(UE, "w1", ttl=60, bind=BIND, now=0)
    reg.tick(now=61, alive=lambda b: True)
    assert reg.tick(now=600, alive=lambda b: True) == []
    events = reg.tick(now=61 + 600, alive=lambda b: True)
    assert kinds(events) == [("stall_escalate", "w1")]
    assert reg.tick(now=2000, alive=lambda b: True) == []


# --------------------------------------------------------------------------- #
# A8 persistence
# --------------------------------------------------------------------------- #
def test_old_flat_file_loads_and_gets_tokens():
    old = {"path:x": {"key": "path:x", "holder": "a", "note": "",
                      "acquired_at": 0, "expires_at": 900, "renewals": 0}}
    reg = LeaseRegistry.from_dict(old)
    lease = reg.get("path:x", now=1)
    assert lease["holder"] == "a" and lease["token"] == 1


def test_queues_and_tokens_survive_a_reload():
    reg = LeaseRegistry()
    reg.acquire("k", "a", now=0)
    reg.release("k", "a", now=1)
    reg.acquire("k", "b", now=2)
    reg.acquire("k", "c", wait=True, now=3)
    doc = json.loads(json.dumps(reg.to_dict()))
    assert doc["version"] == mesh_ops.LEASE_FILE_VERSION
    back = LeaseRegistry.from_dict(doc)
    assert back.get("k", now=4)["token"] == 2
    assert [w["holder"] for w in back.waiters("k", now=4)] == ["c"]
    back.release("k", "b", now=5)
    assert back.get("k", now=5) == {**back.get("k", now=5), "holder": "c", "token": 3}


# --------------------------------------------------------------------------- #
# A9 defaults
# --------------------------------------------------------------------------- #
def test_defaults_and_caps():
    reg = LeaseRegistry()
    assert reg.acquire(UE, "a", now=0)["on_expire"] == "stall"
    assert reg.acquire("integration:milestone/sz-m1", "a", now=0)["on_expire"] == "release"
    assert reg.acquire("path:x", "a", on_expire="stall", now=0)["on_expire"] == "stall"
    with pytest.raises(OpsError, match="on_expire"):
        reg.acquire("z", "a", on_expire="never", now=0)
    assert reg.get(UE, now=1)["owner"] == "yusanghyun-D09"
    assert reg.get("integration:milestone/sz-m1", now=1)["owner"] == ""
    assert reg.acquire("t", "a", ttl=10 ** 6, now=0)["expires_at"] == 3600
    reg.acquire("w", "a", now=0)
    q = reg.acquire("w", "b", wait=True, wait_ttl=10 ** 6, now=0)
    assert q["wait_until"] == 3600
    with pytest.raises(OpsError, match="bind"):
        reg.acquire("b1", "a", bind={"pid": 1}, now=0)
    with pytest.raises(OpsError, match="bind"):
        reg.acquire("b2", "a", bind={"machine": "pc"}, now=0)


def test_table_lists_leases_and_queues():
    reg = LeaseRegistry()
    reg.acquire(UE, "w1", bind=BIND, now=0)
    reg.acquire(UE, "sched", wait=True, now=1)
    rows = reg.table(now=2)
    assert len(rows) == 1
    row = rows[0]
    assert row["key"] == UE and row["owner"] == "yusanghyun-D09"
    assert row["lease"]["holder"] == "w1" and row["token"] == 1
    assert [w["holder"] for w in row["waiters"]] == ["sched"]


# --------------------------------------------------------------------------- #
# B. through the mesh and the lock clock
# --------------------------------------------------------------------------- #
#  B1 bob (guest daemon) holds, alice queues; bob releases -> alice's terminal
#     gets the grant notice (completion criterion 1)
#  B2 a stall key bound to a live process is not handed on at expiry; once the
#     process ends the waiter is granted it (completion criterion 2); a bind on
#     another daemon's machine is cannot-tell and stays stalled
#  B3 a stale token is refused through the mesh (completion criterion 3)
#  B4 force_release: only the holder's parent, or a person
#  B5 a holder whose session ended: its release key goes to the waiter
#  B6 answers carry state / token / expires_in / next
#  B7 GET /api/locks and /api/locks/<key>: columns, window holders, warnings
import asyncio
import os
import subprocess
import sys
import time

from claude_launcher.daemon import lease_clock
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.mesh import MeshError, MeshManager

from test_mesh_ops import _linked_pair, _manager, _register_py_harness, _wire


class Sent:
    """The plan_outbox stand-in: what was typed into which session."""

    def __init__(self):
        self.items = []

    def __call__(self, session, key, kind, text):
        self.items.append((session, kind, text))
        return True

    def to(self, session):
        return [t for s, _, t in self.items if s == session]


def _clock(mm, sent, **kw):
    clock = lease_clock.LeaseClock(mm, deliver=sent, **kw)
    mm.lease_sink = clock.dispatch
    mm.lease_alive = clock.alive
    return clock


def test_mesh_queue_and_grant_notice(home, tmp_path):
    _register_py_harness()
    calls = []

    async def run():
        mgr = _manager()
        mm_a, mm_b = await _linked_pair(mgr, tmp_path, calls)
        sent = Sent()
        clock = _clock(mm_a, sent)
        key = "integration:milestone/sz-m1"
        held = await mm_b.lease("m", "sb", "acquire", key, ttl=600)
        assert held["state"] == "held" and held["token"] == 1
        assert "release" in held["next"]
        queued = await mm_a.lease("m", "sa", "acquire", key, wait=True)
        assert queued["ok"] and queued["state"] == "queued" and queued["position"] == 1
        assert "대기열 1번째" in queued["next"] and "bob" in queued["next"]
        released = await mm_b.lease("m", "sb", "release", key)
        assert released["granted_to"] == "alice"
        assert released["next"] == "놓았습니다. 다음 보유자는 alice입니다."
        [notice] = sent.to("sa")
        assert notice.startswith(f"[claunch lock] m: {key} 를 이제 보유합니다(token 2")
        assert "lease op=release" in notice
        # the queued notice is the caller's own answer, nothing is typed for it
        assert len(sent.items) == 1
        assert mm_a.get("m").leases.get(key)["holder"] == "alice"
        # the queue survives a reload of the authority
        await mm_b.lease("m", "sb", "acquire", key, wait=True)
        mm_a2 = MeshManager(mgr, settle=0.05, root=tmp_path / "meshA")
        mm_a2.machine = "pcA"
        mm_a2.load_all()
        assert [w["holder"] for w in mm_a2.get("m").leases.waiters(key)] == ["bob"]
        assert clock.undelivered == type(clock.undelivered)(maxlen=lease_clock.UNDELIVERED_KEEP)
        await mm_a.shutdown()
        await mm_b.shutdown()
        await mgr.shutdown_all()

    asyncio.run(run())


def test_stall_key_waits_for_the_bound_process(home, tmp_path):
    _register_py_harness()
    calls = []
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])

    async def run():
        mgr = _manager()
        mm_a, mm_b = await _linked_pair(mgr, tmp_path, calls)
        sent = Sent()
        clock = _clock(mm_a, sent, alive=lease_clock.make_alive(mm_a))
        got = await mm_a.lease("m", "sa", "acquire", UE, ttl=60, bind={"pid": proc.pid})
        assert got["on_expire"] == "stall"
        assert got["lease"]["bind"]["machine"] == "pcA"
        await mm_b.lease("m", "sb", "acquire", UE, wait=True)
        mesh = mm_a.get("m")
        later = time.time() + 61
        clock.tick_mesh(mesh, now=later)
        lease = mesh.leases.get(UE, now=later)
        assert lease["holder"] == "alice" and lease["state"] == "stalled"
        assert lease["alive"] is True
        [notice] = sent.to("sa")
        assert "멈춤(stalled)" in notice and "살아 있음" in notice
        # bob is on pcB: its notice is kept as undelivered (relay is stage 5)
        assert [u["to"] for u in clock.undelivered] == ["bob"]
        proc.kill()
        proc.wait()
        clock.tick_mesh(mesh, now=later + 15)
        assert mesh.leases.get(UE, now=later + 15)["holder"] == "bob"
        await mm_a.shutdown()
        await mm_b.shutdown()
        await mgr.shutdown_all()

    try:
        asyncio.run(run())
    finally:
        if proc.poll() is None:
            proc.kill()


def test_bind_on_another_machine_is_cannot_tell(home, tmp_path):
    _register_py_harness()
    calls = []

    async def run():
        mgr = _manager()
        mm_a, mm_b = await _linked_pair(mgr, tmp_path, calls)
        sent = Sent()
        clock = _clock(mm_a, sent, alive=lease_clock.make_alive(mm_a))
        # bob's daemon fills in its own machine name
        got = await mm_b.lease("m", "sb", "acquire", UE, ttl=60, bind={"pid": os.getpid()})
        assert got["lease"]["bind"] == {"machine": "pcB", "pid": os.getpid()} or (
            got["lease"]["bind"]["machine"] == "pcB")
        alive = lease_clock.make_alive(mm_a)
        assert alive({"machine": "pcB", "pid": os.getpid()}) is None
        assert alive({"machine": "pcA", "pid": os.getpid()}) is True
        mesh = mm_a.get("m")
        later = time.time() + 61
        clock.tick_mesh(mesh, now=later)
        clock.tick_mesh(mesh, now=later + 3000)
        lease = mesh.leases.get(UE, now=later + 3000)
        assert lease["state"] == "stalled" and lease["alive"] is None
        await mm_a.shutdown()
        await mm_b.shutdown()
        await mgr.shutdown_all()

    asyncio.run(run())


def test_stale_token_through_the_mesh(home, tmp_path):
    _register_py_harness()
    calls = []

    async def run():
        mgr = _manager()
        mm_a, mm_b = await _linked_pair(mgr, tmp_path, calls)
        first = await mm_b.lease("m", "sb", "acquire", "k")
        await mm_b.lease("m", "sb", "release", "k")
        second = await mm_b.lease("m", "sb", "acquire", "k")
        assert (first["token"], second["token"]) == (1, 2)
        stale = await mm_b.lease("m", "sb", "renew", "k", token=1)
        assert stale["ok"] is False and stale["state"] == "stale"
        assert "token" in stale["next"]
        stale = await mm_b.lease("m", "sb", "release", "k", token=1)
        assert stale["ok"] is False and stale["stale"] is True
        check = await mm_a.lease("m", "sa", "check", "k", token=1)
        assert check["valid"] is False and check["current_token"] == 2
        assert "멈추세요" in check["next"]
        assert (await mm_a.lease("m", "sa", "check", "k", token=2))["valid"] is True
        assert (await mm_b.lease("m", "sb", "release", "k", token=2))["released"] is True
        await mm_a.shutdown()
        await mm_b.shutdown()
        await mgr.shutdown_all()

    asyncio.run(run())


def test_force_release_only_by_parent_or_person(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, settle=0.05, root=tmp_path / "mesh")
        _wire({"pcA": mm}, [])
        for name, parent in (("sp", None), ("sc", "sp"), ("so", None)):
            cwd = tmp_path / f"cwd_{name}"
            cwd.mkdir()
            mgr.create(SessionDef(name=name, harness="py", cwd=str(cwd), rows=80,
                                  parent=parent))
        mm.create("m")
        await mm.join("m", "sp", handle="lead")
        await mm.join("m", "sc", handle="kid")
        await mm.join("m", "so", handle="other")
        sent = Sent()
        _clock(mm, sent)
        await mm.lease("m", "sc", "acquire", "path:x")
        await mm.lease("m", "so", "acquire", "path:x", wait=True)
        with pytest.raises(MeshError, match="parent"):
            await mm.lease("m", "so", "force_release", "path:x", reason="mine now")
        out = await mm.lease("m", "sp", "force_release", "path:x", reason="kid is stuck")
        assert out["released"] is True and out["granted_to"] == "other"
        assert out["forced_by"] == "lead"
        [forced] = sent.to("sc")
        assert "lead가 강제로 해제" in forced and "kid is stuck" in forced
        assert "이제 보유합니다" in sent.to("so")[0]
        # a person may always
        person = await mm.lease_by_user("m", "force_release", "path:x", reason="cleanup")
        assert person["released"] is True and person["forced_by"] == "user"
        with pytest.raises(MeshError):
            await mm.lease_by_user("m", "acquire", "path:x")
        await mm.shutdown()
        await mgr.shutdown_all()

    asyncio.run(run())


def test_ended_session_hands_its_key_to_the_waiter(home, tmp_path):
    _register_py_harness()
    calls = []

    async def run():
        mgr = _manager()
        mm_a, mm_b = await _linked_pair(mgr, tmp_path, calls)
        sent = Sent()
        ended = set()
        clock = _clock(mm_a, sent, session_ended=lambda s: s in ended)
        await mm_a.lease("m", "sa", "acquire", "path:y")
        await mm_a.lease("m", "sa", "acquire", UE, bind={"pid": os.getpid()})
        await mm_b.lease("m", "sb", "acquire", "path:y", wait=True)
        mesh = mm_a.get("m")
        clock.tick_mesh(mesh)
        assert mesh.leases.get("path:y")["holder"] == "alice"
        ended.add("sa")
        clock.tick_mesh(mesh)
        assert mesh.leases.get("path:y")["holder"] == "bob"
        # the stall key's bound process (this one) still runs: kept, stalled
        assert mesh.leases.get(UE)["state"] == "stalled"
        await mm_a.shutdown()
        await mm_b.shutdown()
        await mgr.shutdown_all()

    asyncio.run(run())


def test_api_locks(home, tmp_path):
    _register_py_harness()
    calls = []

    async def run():
        from aiohttp.test_utils import TestClient, TestServer

        from claude_launcher.daemon.api import build_app

        mgr = _manager()
        mm_a, mm_b = await _linked_pair(mgr, tmp_path, calls)
        mm_a.create("m2")
        await mm_a.join("m2", "sx", handle="xavier")

        class Window:
            def status(self):
                return {"holders": [{"grant_id": "g-1", "session": "sa", "cls": "targeted",
                                     "label": "pytest", "pid": 11, "acquired_at": "t"}]}

        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm_a)
        # Only status() is read by the lock screen; the real window manager
        # is not needed.
        app["window"] = Window()
        sent = Sent()
        clock = _clock(mm_a, sent)
        app["lease_clock"] = clock
        client = TestClient(TestServer(app))
        await client.start_server()
        auth = {"Authorization": "Bearer sekrit"}
        try:
            key = "integration:milestone/sz-m1"
            await mm_a.lease("m", "sa", "acquire", UE, bind={"pid": os.getpid()}, note="build")
            await mm_b.lease("m", "sb", "acquire", UE, wait=True)
            await mm_a.lease("m", "sa", "acquire", key)
            await mm_a.lease("m2", "sx", "acquire", key)
            resp = await client.get("/api/locks", headers=auth)
            assert resp.status == 200, await resp.text()
            view = await resp.json()
            assert view["columns"] == list(lease_clock.LOCK_COLUMNS)
            rows = {(r["mesh"], r["key"]): r for r in view["locks"]}
            ue = rows[("m", UE)]
            assert ue["holder"] == "alice" and ue["owner"] == "yusanghyun-D09"
            assert ue["on_expire"] == "stall" and ue["token"] == 1 and ue["state"] == "held"
            assert [w["holder"] for w in ue["waiters"]] == ["bob"]
            assert 0 < ue["expires_in"] <= 900
            assert set(lease_clock.LOCK_COLUMNS) <= set(ue)
            assert view["window"]["holders"][0]["grant_id"] == "g-1"
            # the same key held in two meshes is warned about
            [warning] = view["warnings"]
            assert key in warning and "m:alice" in warning and "m2:xavier" in warning
            # one key, one row per mesh
            resp = await client.get(f"/api/locks/{key}", headers=auth)
            one = await resp.json()
            assert sorted(r["mesh"] for r in one["locks"]) == ["m", "m2"]
            assert len(one["warnings"]) == 1
            resp = await client.get(f"/api/locks/{UE}", headers=auth)
            assert [r["key"] for r in (await resp.json())["locks"]] == [UE]
            # an agent is refused: by_user would skip the arbiter check, so
            # only a person takes a key here -- whether it declares itself
            # with the actor header or with the session header alone
            from claude_launcher.daemon import actors
            for header in ({actors.HEADER: "agent:sb"}, {actors.SESSION_HEADER: "sb"},
                           {actors.HEADER: "cflow:sb"}):
                resp = await client.post("/api/locks/force-release",
                                         headers={**auth, **header},
                                         json={"mesh": "m", "key": UE, "reason": "mine now"})
                assert resp.status == 403, (header, await resp.text())
                assert "person" in (await resp.json())["error"]
            resp = await client.get(f"/api/locks/{UE}", headers=auth)
            [row] = (await resp.json())["locks"]
            assert row["holder"] == "alice" and row["token"] == 1
            # a person's forced release (no actor header: the web UI, or
            # 'claunch lock force-release' in the user's own shell)
            resp = await client.post("/api/locks/force-release", headers=auth,
                                     json={"mesh": "m", "key": UE, "reason": "done"})
            out = await resp.json()
            assert out["released"] is True and out["granted_to"] == "bob"
            resp = await client.post("/api/locks/force-release", headers=auth, json={})
            assert resp.status == 400
            # the old lease route takes the new arguments
            resp = await client.post("/api/mesh/m/leases", headers=auth, json={
                "actor": "sa", "op": "acquire", "key": UE, "wait": True})
            assert (await resp.json())["state"] == "queued"
        finally:
            await client.close()
            await mm_a.shutdown()
            await mm_b.shutdown()
            await mgr.shutdown_all()

    asyncio.run(run())


def test_locks_view_draws_a_silent_mesh_as_an_error(home, tmp_path, monkeypatch):
    """The lock screen asks every mesh at once, each on its own timeout: a
    mesh that does not answer is an error row, and the others are drawn."""
    from claude_launcher.daemon import api

    monkeypatch.setattr(api, "LOCKS_MESH_TIMEOUT", 0.2)

    async def run():
        from aiohttp.test_utils import TestClient, TestServer

        mgr = _manager()
        _register_py_harness()
        mm = MeshManager(mgr, settle=0.05, root=tmp_path / "mesh")
        _wire({"pcA": mm}, [])
        cwd = tmp_path / "cwd_sa"
        cwd.mkdir()
        mgr.create(SessionDef(name="sa", harness="py", cwd=str(cwd), rows=80))
        mm.create("m")
        mm.create("slow")
        await mm.join("m", "sa", handle="alice")
        await mm.lease("m", "sa", "acquire", "path:x")
        real = mm.lease_by_user
        started = []

        async def lease_by_user(name, op, *a, **kw):
            started.append(name)
            if name == "slow":
                await asyncio.sleep(30)
            return await real(name, op, *a, **kw)

        mm.lease_by_user = lease_by_user
        app = api.build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            t0 = time.monotonic()
            resp = await client.get("/api/locks", headers={"Authorization": "Bearer sekrit"})
            took = time.monotonic() - t0
            assert resp.status == 200, await resp.text()
            view = await resp.json()
            assert sorted(started) == ["m", "slow"]
            assert [(r["mesh"], r["key"]) for r in view["locks"]] == [("m", "path:x")]
            assert took < 5, took
            [err] = view["errors"]
            assert err["mesh"] == "slow" and "no answer within" in err["error"]
        finally:
            await client.close()
            await mm.shutdown()
            await mgr.shutdown_all()

    asyncio.run(run())


def test_wait_timeout_and_unanswered_expiry_notices_say_what_to_do():
    ev = {"event": "wait_timeout", "key": "k", "holder": "sched", "held_by": "w1"}
    [(to, text)] = lease_clock.notices("m", ev)
    assert to == "sched" and "다음 할 일" in text and "wait=true" in text and "w1" in text
    ev = {"event": "expired", "key": "k", "holder": "w1", "unanswered": True,
          "lease": {"token": 4}}
    [(to, text)] = lease_clock.notices("m", ev)
    assert "응답이 없어" in text and "다음 할 일" in text and "token 4" in text
    ev = {"event": "stalled", "key": UE, "holder": "w1", "waiters": ["sched"],
          "lease": {"token": 1, "bind": BIND, "alive": None}}
    got = dict(lease_clock.notices("m", ev, arbiter="lead"))
    assert set(got) == {"w1", "sched", "lead"}
    assert "생존 미확인" in got["w1"] and "force_release" in got["lead"]
    card = lease_clock.user_card_text("m", {"key": UE, "holder": "w1", "lease": {"token": 1}})
    assert "claunch lock force-release" in card
