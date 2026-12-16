"""Open windows of a session (claunch-yoqw5).

On 2026-12-16 a milestone integrate lost a 78-minute place in the queue to a
daemon restart (its ``claunch window run`` client died with the session's
harness), and a request the local window could not grant at once was lent
to a pool worker that failed at checkout. Pinned here:

* ``--no-lend`` keeps a request off the pool and every peer;
* a ``window run`` in a session is kept in the session's open windows and
  keeps its place while the session lives, past ``REATTACH_GRACE``;
* the same session, cwd and command take that place back after a restart
  (same request id, same order); another command is a new request; two
  candidates are not chosen between; a live client's place is never taken;
* the reminder and the restart notice carry the open window lines.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import types
from types import SimpleNamespace

import pytest

from claude_launcher import cli_window, test_window
from claude_launcher.daemon import restart_notice, session_reminder
from claude_launcher.daemon import window as window_mod
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.window import WindowManager


class _Manager:
    def __init__(self, restore_pending: bool = False):
        self.states = {}
        self.restore_pending = restore_pending

    def set(self, name: str, exited: bool) -> None:
        self.states[name] = exited

    def get(self, name: str):
        if name not in self.states:
            raise KeyError(name)
        return SimpleNamespace(exited=self.states[name])


def _make(tmp_path, manager=None) -> WindowManager:
    shape = dict(window_mod.DEFAULT_LIMITS, lane_targeted=0, lane_sweep=0)
    return WindowManager(
        manager,
        caps=lambda: (1, 0),
        limits=lambda: shape,
        state_path=tmp_path / "window.json",
        cores=32,
    )


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _track(cmd="pytest -q", cwd="C:/w/tree", commit="a" * 40) -> dict:
    argv = cmd.split()
    return {"cwd": cwd, "fingerprint": test_window.command_fingerprint(argv),
            "summary": cmd, "argv": argv, "commit": commit}


def _sessions(*names):
    mgr = _Manager()
    for name in names:
        mgr.set(name, False)
    return mgr


async def _queue_detached(w, session, track, *, pid=None, request_id=None):
    """A tracked waiter whose long-poll then broke (the handler cancelled)."""
    task = asyncio.create_task(w.acquire(
        "sweep", session=session, pid=pid or os.getpid(), wait=60, bound=True,
        request_id=request_id, track=track))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    return [q for q in w.status()["queue"] if q["session"] == session][-1]["grant_id"]


# --------------------------------------------------------------------------- #
# --no-lend
# --------------------------------------------------------------------------- #
class _Router:
    def __init__(self):
        self.asked = []

    def wants(self, entry, local_free=False):
        self.asked.append(entry["grant_id"])
        return None


def test_a_no_lend_request_is_never_offered_to_the_pool_or_a_peer(tmp_path):
    async def run():
        w = _make(tmp_path)
        router = _Router()
        w.pool_router = router
        held = await w.acquire("sweep", session="a", pid=os.getpid())
        info = {"toplevel": str(tmp_path), "pytest_args": ["-q"]}
        lendable = asyncio.create_task(w.acquire(
            "sweep", session="b", pid=os.getpid(), wait=30, borrow=dict(info)))
        local = asyncio.create_task(w.acquire(
            "sweep", session="c", pid=os.getpid(), wait=30, borrow=dict(info),
            no_lend=True))
        await asyncio.sleep(0.05)
        queue = {q["session"]: q for q in w.status()["queue"]}
        # The pool was asked about the lendable request only.
        assert router.asked == [queue["b"]["grant_id"]]
        assert queue["c"]["no_lend"] and "borrow_info" not in queue["c"]
        # The pool's dispatch reads borrowable(): the no-lend one is not there.
        assert [e["grant_id"] for e in w.borrowable()] == [queue["b"]["grant_id"]]
        refused = w.borrow(queue["c"]["grant_id"], "peer")
        assert not refused["ok"] and "--no-lend" in refused["error"]
        w.release(held["grant_id"])
        first = await asyncio.wait_for(lendable, 2)
        w.release(first["grant_id"])
        assert (await asyncio.wait_for(local, 2))["granted"]

    asyncio.run(run())


def test_window_run_no_lend_sends_no_borrow_info(monkeypatch, tmp_path):
    seen = {}

    def fake_acquire(cls, **kw):
        seen.update(kw)
        raise test_window.WindowUnavailable("stop here")

    monkeypatch.setattr(test_window, "acquire", fake_acquire)
    monkeypatch.setattr("claude_launcher.tree_setup.ensure", lambda *a, **k: None)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    args = argparse.Namespace(command=["--", "echo", "hi"], cls="targeted", wait=1.0,
                              label=None, workers=0, no_setup=True, no_lend=True)
    assert cli_window._cmd_run(args) == 1
    assert seen["no_lend"] is True and seen["borrow_command"] is None


# --------------------------------------------------------------------------- #
# taking a kept place back
# --------------------------------------------------------------------------- #
def test_a_restart_then_the_same_command_takes_the_same_place_back(tmp_path):
    """The client died with the daemon; the next daemon keeps the place and
    the session's next identical ``window run`` takes it: same request id,
    still ahead of the request that queued behind it."""
    async def run():
        mgr = _sessions("a", "b", "c")
        w = _make(tmp_path, manager=mgr)
        w._daemon_pid = _dead_pid()             # this daemon is about to "exit"
        held = await w.acquire("sweep", session="a", pid=os.getpid())
        rid = await _queue_detached(w, "b", _track())
        behind = asyncio.create_task(w.acquire("sweep", session="c", pid=os.getpid(), wait=60))
        await asyncio.sleep(0.05)
        behind.cancel()
        with pytest.raises(asyncio.CancelledError):
            await behind

        # The next daemon process, its sessions still being restored.
        booting = _Manager(restore_pending=True)
        w2 = _make(tmp_path, manager=booting)
        assert [q["grant_id"] for q in w2.status()["queue"]] == [rid]
        assert w2.open_windows("b")[0]["state"] == window_mod.OPEN_WAITING
        booting.states.update({"a": False, "b": False, "c": False})
        booting.restore_pending = False
        later = asyncio.create_task(w2.acquire("sweep", session="c", pid=os.getpid(), wait=60))
        await asyncio.sleep(0.05)
        back = asyncio.create_task(w2.acquire(
            "sweep", session="b", pid=os.getpid(), wait=60, bound=True,
            track=_track(commit="b" * 40)))
        await asyncio.sleep(0.05)
        order = [q["grant_id"] for q in w2.status()["queue"]]
        assert order[0] == rid and len(order) == 2
        w2.release(held["grant_id"])
        result = await asyncio.wait_for(back, 2)
        assert result["granted"] and result["grant_id"] == rid
        assert result["adopted"] and result["asked_commit"] == "a" * 40
        assert w2.open_windows("b")[0]["state"] == window_mod.OPEN_RUNNING
        w2.release(rid)
        assert (await asyncio.wait_for(later, 2))["granted"]
        assert w2.open_windows("b")[0]["state"] == window_mod.OPEN_DONE

    asyncio.run(run())


def test_another_command_is_a_new_request(tmp_path):
    async def run():
        w = _make(tmp_path, manager=_sessions("a", "b"))
        held = await w.acquire("sweep", session="a", pid=os.getpid())
        rid = await _queue_detached(w, "b", _track("pytest -q"))
        other = asyncio.create_task(w.acquire(
            "sweep", session="b", pid=os.getpid(), wait=60, bound=True,
            track=_track("pytest -x")))
        await asyncio.sleep(0.05)
        ids = [q["grant_id"] for q in w.status()["queue"]]
        assert len(ids) == 2 and ids[0] == rid
        # Another cwd with the same command is a new request too.
        elsewhere = asyncio.create_task(w.acquire(
            "sweep", session="b", pid=os.getpid(), wait=60, bound=True,
            track=_track("pytest -q", cwd="C:/w/other")))
        await asyncio.sleep(0.05)
        assert len(w.status()["queue"]) == 3
        for task in (other, elsewhere):
            task.cancel()
        w.release(held["grant_id"])

    asyncio.run(run())


def test_two_candidates_are_not_chosen_between(tmp_path):
    async def run():
        w = _make(tmp_path, manager=_sessions("a", "b"))
        held = await w.acquire("sweep", session="a", pid=os.getpid())
        # Both queued while their clients live (a live place is not taken),
        # then both clients are lost.
        tasks = [asyncio.create_task(w.acquire(
            "sweep", session="b", pid=os.getpid(), wait=60, bound=True, track=_track()))
            for _ in range(2)]
        await asyncio.sleep(0.05)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        first, second = [q["grant_id"] for q in w.status()["queue"]]
        answer = await w.acquire("sweep", session="b", pid=os.getpid(), wait=60,
                                 bound=True, track=_track())
        assert answer["granted"] is False and answer["ambiguous"]
        assert "error" not in answer           # a 200 answer, not a 400 the client retries
        assert {c["request_id"] for c in answer["candidates"]} == {first, second}
        assert len(w.status()["queue"]) == 2   # nothing new was queued
        w.release(held["grant_id"])

    asyncio.run(run())


def test_a_live_clients_place_is_never_taken(tmp_path):
    async def run():
        w = _make(tmp_path, manager=_sessions("a", "b"))
        held = await w.acquire("sweep", session="a", pid=os.getpid())
        waiting = asyncio.create_task(w.acquire(
            "sweep", session="b", pid=os.getpid(), wait=60, bound=True, track=_track()))
        await asyncio.sleep(0.05)
        [rid] = [q["grant_id"] for q in w.status()["queue"]]
        again = asyncio.create_task(w.acquire(
            "sweep", session="b", pid=os.getpid(), wait=60, bound=True, track=_track()))
        await asyncio.sleep(0.05)
        queue = w.status()["queue"]
        assert len(queue) == 2 and queue[0]["grant_id"] == rid
        assert not queue[0].get("detached_at")
        by_id = await w.acquire("sweep", session="b", pid=os.getpid(), wait=60, bound=True,
                                adopt=rid)
        assert by_id["refused"] and "live client" in by_id["reason"]
        w.release(held["grant_id"])
        got = await asyncio.wait_for(waiting, 2)
        assert got["granted"] and got["grant_id"] == rid and not got.get("adopted")
        w.release(rid)
        w.release((await asyncio.wait_for(again, 2))["grant_id"])

    asyncio.run(run())


def test_a_kept_place_outlives_the_grace_and_goes_with_its_session(tmp_path, monkeypatch):
    async def run():
        mgr = _sessions("a", "b", "c")
        w = _make(tmp_path, manager=mgr)
        held = await w.acquire("sweep", session="a", pid=os.getpid())
        # Its client exited without the long-poll saying so: a dead pid.
        task = asyncio.create_task(w.acquire(
            "sweep", session="b", pid=_dead_pid(), wait=60, bound=True, track=_track()))
        await asyncio.sleep(0.05)
        task.cancel()
        # An untracked waiter of another session, detached the same way and
        # kept by its request id only: the control that shows the reap below
        # really ran past the grace.
        loose = await _queue_detached(w, "c", None, request_id="0123456789ab")
        assert loose == "0123456789ab"
        monkeypatch.setattr(window_mod, "REATTACH_GRACE", 0.0)
        await asyncio.sleep(0.01)
        # An acquire runs the reap; the grace is past for both waiters.
        await w.acquire("targeted", session="a", pid=os.getpid(), wait=0)
        assert [q["session"] for q in w.status()["queue"]
                if q["session"] in ("b", "c")] == ["b"]
        assert loose not in [q["grant_id"] for q in w.status()["queue"]]
        w.release(held["grant_id"])            # grants nobody: no client
        assert w.status()["holders"] == []
        [kept] = w.status()["queue"]
        assert kept["detached_at"]
        mgr.set("b", True)                     # the session ends
        assert (await w.acquire("targeted", session="a", pid=os.getpid()))["granted"]
        assert w.status()["queue"] == []
        assert w.open_windows("b") == []

    asyncio.run(run())


def test_window_wait_takes_a_place_by_id_and_answers_an_ended_one(tmp_path):
    async def run():
        w = _make(tmp_path, manager=_sessions("a", "b"))
        held = await w.acquire("sweep", session="a", pid=os.getpid())
        rid = await _queue_detached(w, "b", _track())
        other = await w.acquire("sweep", session="a", pid=os.getpid(), wait=1,
                                bound=True, adopt=rid)
        assert other["refused"]                 # another session's request
        took = asyncio.create_task(w.acquire(
            "sweep", session="b", pid=os.getpid(), wait=60, bound=True, adopt=rid))
        await asyncio.sleep(0.05)
        w.release(held["grant_id"])
        got = await asyncio.wait_for(took, 2)
        assert got["granted"] and got["grant_id"] == rid and got["cls"] == "sweep"
        assert got["track"]["argv"] == ["pytest", "-q"]
        w.report_result(rid, {"exit_code": 0, "outcome": "passed", "commit": "c" * 40})
        w.release(rid)
        ended = await w.acquire("sweep", session="b", pid=os.getpid(), wait=1,
                                bound=True, adopt=rid)
        assert ended["done"]["result"]["exit_code"] == 0
        assert ended["done"]["commit"] == "c" * 40

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the lines a session reads
# --------------------------------------------------------------------------- #
def test_open_window_lines_tell_an_ended_window_once(tmp_path):
    async def run():
        w = _make(tmp_path, manager=_sessions("a", "b"))
        held = await w.acquire("sweep", session="a", pid=os.getpid())
        rid = await _queue_detached(w, "b", _track())
        [line] = w.open_window_lines_for("b")
        assert rid in line and "waiting" in line and f"claunch window wait {rid}" in line
        assert w.open_windows_told("b", [line]) == 0    # a waiting one stays
        assert w.open_window_lines_for("b") == [line]
        w.cancel(rid)
        [ended] = w.open_window_lines_for("b")
        assert rid in ended and "done" in ended and "cancelled" in ended
        # Reading is not telling: a held or skipped delivery keeps the line.
        assert w.open_window_lines_for("b") == [ended]
        assert w.open_windows_told("b", ["some other line"]) == 0
        assert w.open_windows_told("b", [ended]) == 1
        assert w.open_window_lines_for("b") == []
        w.release(held["grant_id"])

    asyncio.run(run())


def test_the_reminder_situation_carries_open_window_lines():
    mgr = SimpleNamespace(
        get=lambda name: SimpleNamespace(sdef=SimpleNamespace(parent="")),
        live_children=lambda name: [],
    )
    line = "open window: 0123456789ab 'pytest' waiting -- ..."
    lines = session_reminder.situation_lines("s", mgr, None, 0, [line])
    assert lines[0].startswith("-- around you right now") and lines[-1] == line
    assert session_reminder.situation_lines("s", mgr, None, 0, []) == []

    service = session_reminder.SessionReminderService(
        mgr, None, window=SimpleNamespace(open_window_lines_for=lambda name: [line]))
    assert asyncio.run(service._open_window_lines("s")) == [line]


class _NoticeSession:
    def __init__(self, name):
        self.sdef = SessionDef(name=name, cwd="")
        self.exited = False
        self.screen = types.SimpleNamespace(bracketed_paste=True)
        self.delivered = []

    def status(self, threshold=None):
        return "idle"

    async def deliver(self, text):
        self.delivered.append(text)
        return True


def test_the_restart_notice_carries_open_window_lines(home, monkeypatch):
    monkeypatch.setattr(restart_notice, "INPUT_SETTLE", 0.0)
    session = _NoticeSession("s45")
    debt = {"session": "s45", "kind": "requested", "created_at": "t",
            "text": "---\n# claunch: daemon restart\nsession: s45\n---"}
    notice = restart_notice.RestartNotice(
        SimpleNamespace(get=lambda name: session), [debt], poll=0.01, window=5.0,
        extra_lines=lambda name: [f"open window: x for {name}"])

    async def drain():
        notice.start()
        await asyncio.wait_for(notice._task, 5)

    asyncio.run(drain())
    [text] = session.delivered
    assert text.endswith("session: s45\nopen window: x for s45\n---")


class _HeldOnce(_NoticeSession):
    """A composer with an unsent line first: the first delivery is held."""

    async def deliver(self, text):
        self.delivered.append(text)
        return len(self.delivered) > 1


def test_a_held_restart_notice_still_carries_the_ended_window(home, monkeypatch, tmp_path):
    monkeypatch.setattr(restart_notice, "INPUT_SETTLE", 0.0)

    async def run():
        w = _make(tmp_path, manager=_sessions("a", "s45"))
        held = await w.acquire("sweep", session="a", pid=os.getpid())
        rid = await _queue_detached(w, "s45", _track())
        w.cancel(rid)
        w.release(held["grant_id"])
        session = _HeldOnce("s45")
        debt = {"session": "s45", "kind": "requested", "created_at": "t",
                "text": "---\n# claunch: daemon restart\nsession: s45\n---"}
        notice = restart_notice.RestartNotice(
            SimpleNamespace(get=lambda name: session), [debt], poll=0.01, window=5.0,
            extra_lines=w.open_window_lines_for, extra_told=w.open_windows_told)
        notice.start()
        await asyncio.wait_for(notice._task, 5)
        first, landed = session.delivered
        assert rid in first and rid in landed     # the retry still carries it
        assert w.open_window_lines_for("s45") == []   # told once it landed

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the client
# --------------------------------------------------------------------------- #
def test_window_run_exits_87_and_lists_the_candidates(monkeypatch, capsys):
    def fake_acquire(cls, **kw):
        assert kw["track"]["fingerprint"] == test_window.command_fingerprint(["echo", "hi"])
        raise test_window.ReattachAmbiguous("2 waiting", [
            {"request_id": "aaaaaaaaaaaa"}, {"request_id": "bbbbbbbbbbbb"}])

    monkeypatch.setattr(test_window, "acquire", fake_acquire)
    monkeypatch.setattr("claude_launcher.tree_setup.ensure", lambda *a, **k: None)
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    monkeypatch.setattr(test_window, "head_commit", lambda cwd: None)
    args = argparse.Namespace(command=["--", "echo", "hi"], cls="targeted", wait=1.0,
                              label=None, workers=0, no_setup=True, no_lend=False)
    assert cli_window._cmd_run(args) == cli_window.REATTACH_AMBIGUOUS_EXIT == 87
    err = capsys.readouterr().err
    assert "aaaaaaaaaaaa" in err and "bbbbbbbbbbbb" in err and "window wait" in err


def test_the_fingerprint_follows_the_argv_and_not_the_commit(tmp_path):
    a = test_window.run_track(["pytest", "-q"], cwd=tmp_path)
    b = test_window.run_track(["pytest", "-q"], cwd=tmp_path)
    c = test_window.run_track(["pytest", "-x"], cwd=tmp_path)
    assert a["fingerprint"] == b["fingerprint"] != c["fingerprint"]
    assert a["cwd"] == str(tmp_path.resolve()) and "commit" not in a  # not a git tree


def test_a_taken_back_place_says_which_commit_it_measures(monkeypatch, capsys, tmp_path):
    grant = SimpleNamespace(grant_id="0123456789ab", asked_commit="a" * 40)
    monkeypatch.setattr(test_window, "head_commit", lambda cwd: "b" * 40)
    cli_window._measured_lines("window run", grant, tmp_path)
    err = capsys.readouterr().err.splitlines()
    assert err[0] == ("window run: took back waiting request 0123456789ab; "
                      "this result measures bbbbbbbbbbbb")
    assert "WARNING" in err[1] and "aaaaaaaaaaaa" in err[1]
