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
