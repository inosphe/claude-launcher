"""A canvas tile attaches as a viewer, not as a person.

Contract ``claunch-canvas-view-mode-e6w1s`` 2.2 and 2.4 give the attach frame
three options and the refusal two reasons. They exist because a canvas holds
several sessions at once and only one of them is being read: without them,
opening a canvas would wake every held session in it, count every tile as
somebody looking, and record a visit for each -- so the rail's "마지막 열람"
line would say the reader had been in three sessions at once, and every
session's scrollback would be raised for tiles nobody had scrolled.

What is pinned here is the daemon half of 4절 3단계's verification list:

- ``focused: false`` attaches as a viewer for sizing (its ``resize`` follows
  the same ownership rule as any other viewer's) and as nobody looking (the
  scrollback limit stays at the background size);
- ``wake: false`` refuses a held session with ``held`` instead of resurrecting
  it, and ``wake: true`` (the press on the tile) does wake it;
- ``visit`` is stamped when the tile becomes focused, and not before -- with
  the closing stamp following the same flag, so an attach never closes a visit
  it did not open;
- an unknown name is ``missing``, the reason the tile draws an ended window
  from rather than retrying;
- the budget, not ``attach_error``, is what keeps a 17th channel off the socket
  (contract 2.1: ``attach_error``를 상태 전이 수단으로 쓰지 않는다).
"""

from __future__ import annotations

import asyncio
import json
import sys
import time

import pytest
from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import store
from claude_launcher.daemon import channel
from claude_launcher.daemon import session as session_mod
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.screen import BACKGROUND_HISTORY

BEARER = {"Authorization": "Bearer sekrit"}

CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)


def _harness():
    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )


async def _serve(mgr) -> TestClient:
    app = build_app(mgr, "sekrit", started_at=time.monotonic())
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


async def _live(mgr, name, cwd):
    mgr.create(SessionDef(name=name, harness="py", cwd=str(cwd)))
    session = mgr.get(name)
    await session.wait_for("idle", timeout=10.0, threshold=0.5)
    return session


async def _until(ws, want, ch=None, timeout=10.0):
    """The next text frame of type ``want`` on channel ``ch`` if given."""

    async def pump():
        while True:
            msg = await ws.receive()
            if msg.type is not WSMsgType.TEXT:
                continue
            frame = json.loads(msg.data)
            if frame.get("type") != want:
                continue
            if ch is not None and frame.get("ch") != ch:
                continue
            return frame

    return await asyncio.wait_for(pump(), timeout)


async def _settle(session, cols, rows, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if (session.sdef.cols, session.sdef.rows) == (cols, rows):
            return True
        await asyncio.sleep(0.05)
    return False


# --------------------------------------------------------------------------- #
# sizing: an unfocused viewer is still a viewer
# --------------------------------------------------------------------------- #
def test_an_unfocused_channel_takes_the_size_when_nobody_holds_it(home, tmp_path):
    """``focused: false`` is about who is reading, not who may size.

    A canvas tile is the only viewer of the sessions on it, so if an
    unfocused attach could not take the size, every tile but the focused one
    would mirror a grid nobody set and draw a screen at the wrong width. The
    ownership rule itself is unchanged: first come holds it, and another
    viewer's ``resize`` is refused while it does.
    """
    _harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        client = await _serve(mgr)
        try:
            session = await _live(mgr, "s1", tmp_path)
            async with client.ws_connect("/api/control/ws", headers=BEARER) as ws:
                await _until(ws, "init")
                await ws.send_json({
                    "type": "attach", "ch": 1, "session": "s1",
                    "focused": False, "visit": False, "wake": False,
                })
                await _until(ws, "attached", ch=1)
                assert (await _until(ws, "init", ch=1))["owner"] is True, (
                    "an unfocused tile did not take a free size, so it mirrors "
                    "a grid that was never sized for it")

                await ws.send_bytes(channel.pack(1, b""))  # keep the lane warm
                await ws.send_json({"type": "resize", "ch": 1, "cols": 100, "rows": 30})
                assert await _settle(session, 100, 30), (
                    "the unfocused channel's resize did not reach the PTY")

                # And the same ownership rule: a second viewer cannot size
                # while the first holds it.
                await ws.send_json({
                    "type": "attach", "ch": 2, "session": "s1", "focused": True,
                })
                await _until(ws, "attached", ch=2)
                await _until(ws, "init", ch=2)
                await ws.send_json({"type": "resize", "ch": 2, "cols": 150, "rows": 40})
                held = await _until(ws, "size_owner", ch=2)
                assert held["held"] is True and held["owner"] is False
                assert not await _settle(session, 150, 40, timeout=0.5)
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_an_unfocused_channel_does_not_raise_the_scrollback_limit(home, tmp_path):
    """``BACKGROUND_HISTORY`` is what an unread session keeps.

    ``set_viewer_focused`` is what moves the limit, and ``subscribe`` marks a
    fresh viewer focused. A tile nobody is reading must not go through that
    door, or a canvas of five tiles would hold five sessions' full scrollbacks
    for a page showing all of them at a glance.
    """
    _harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=2000, restore_default=True)
        client = await _serve(mgr)
        try:
            session = await _live(mgr, "s1", tmp_path)
            before = session.screen.history_limit
            async with client.ws_connect("/api/control/ws", headers=BEARER) as ws:
                await _until(ws, "init")
                await ws.send_json({
                    "type": "attach", "ch": 1, "session": "s1",
                    "focused": False, "visit": False,
                })
                await _until(ws, "attached", ch=1)
                await _until(ws, "init", ch=1)
                assert not session.is_focused(), (
                    "an unfocused tile counted as somebody looking")
                assert session.screen.history_limit == before <= BACKGROUND_HISTORY, (
                    f"the tile raised the scrollback limit to "
                    f"{session.screen.history_limit} (was {before})")

                # Becoming the focused tile is what raises it.
                await ws.send_json({"type": "focus", "ch": 1, "focused": True})
                for _ in range(100):
                    if session.is_focused():
                        break
                    await asyncio.sleep(0.05)
                assert session.is_focused(), "focus did not reach the session"
                assert session.screen.history_limit == 2000
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# hold: wake on a press, not on a restore
# --------------------------------------------------------------------------- #
def test_wake_false_refuses_a_held_session_and_wake_true_brings_it_back(
    home, tmp_path,
):
    """Opening a canvas is not a reason for every held session in it to run.

    So the automatic attach says ``wake: false`` and is refused with ``held``
    -- a reason, not a sentence, because the tile draws a stopped window from
    it. A press on the tile sends ``wake: true`` and that is the wake.
    """
    _harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mgr.resumable = lambda s: True
        client = await _serve(mgr)
        try:
            session = await _live(mgr, "s1", tmp_path)
            mgr.hold("s1", reason="canvas test")
            await session.wait_for("exited", timeout=10.0, threshold=0.5)
            assert mgr.get("s1").held_at

            async with client.ws_connect("/api/control/ws", headers=BEARER) as ws:
                await _until(ws, "init")
                await ws.send_json({
                    "type": "attach", "ch": 1, "session": "s1",
                    "focused": False, "visit": False, "wake": False,
                })
                refused = await _until(ws, "attach_error", ch=1)
                assert refused["error"] == channel.HELD, refused
                assert mgr.get("s1").exited, "a wake: false attach resurrected it"

                # The press: same channel, wake now allowed.
                await ws.send_json({
                    "type": "attach", "ch": 1, "session": "s1", "wake": True,
                })
                await _until(ws, "attached", ch=1)
                await _until(ws, "init", ch=1)
                awake = mgr.get("s1")
                for _ in range(150):
                    if not awake.exited:
                        break
                    await asyncio.sleep(0.1)
                assert not awake.exited and awake.held_at is None, (
                    "the press on the tile did not wake the session")
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_an_attach_during_a_pending_restore_waits_for_the_session(home, tmp_path):
    """A canvas that reconnects right after a restart names sessions the boot
    restore has not adopted yet.

    The port is bound before the fleet comes back, so the manager does not hold
    them for a while. Answering ``missing`` at once drew an ended tile for a
    live session (claunch-5qb5u); the attach waits the window out instead.

    The wait is a task of its own, so it must not hold the receive loop: a
    tile whose session is back already attaches while another one waits.
    """
    _harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mgr.expect_restore()          # the boot says a restore is coming
        client = await _serve(mgr)
        try:
            async with client.ws_connect("/api/control/ws", headers=BEARER) as ws:
                await _until(ws, "init")
                mgr.create(SessionDef(name="now", harness="py", cwd=str(tmp_path)))
                await ws.send_json(
                    {"type": "attach", "ch": 1, "session": "late"})
                # Nothing is refused while the restore is still coming.
                await asyncio.sleep(0.5)
                # A session the restore brought back already is served at
                # once, not behind the other tile's wait.
                started = time.monotonic()
                await ws.send_json({"type": "attach", "ch": 2, "session": "now"})
                await _until(ws, "attached", ch=2)
                assert time.monotonic() - started < 3.0
                mgr.create(SessionDef(name="late", harness="py", cwd=str(tmp_path)))
                await _until(ws, "attached", ch=1)
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


def test_a_detach_cancels_an_attach_waiting_on_the_restore(home, tmp_path):
    """A tile the reader closed must not come alive when the restore reaches
    its session: the canvas has dropped the channel and would draw an attach
    it no longer holds a link for."""
    _harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mgr.expect_restore()
        client = await _serve(mgr)
        try:
            async with client.ws_connect("/api/control/ws", headers=BEARER) as ws:
                await _until(ws, "init")
                await ws.send_json(
                    {"type": "attach", "ch": 1, "session": "late"})
                await asyncio.sleep(0.3)
                await ws.send_json({"type": "detach", "ch": 1})
                mgr.create(SessionDef(name="late", harness="py", cwd=str(tmp_path)))
                with pytest.raises(asyncio.TimeoutError):
                    await _until(ws, "attached", ch=1, timeout=2.0)
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


def test_an_unknown_session_is_missing_rather_than_a_sentence(home, tmp_path):
    """The canvas draws an ended window from ``missing`` and does not retry.

    It used to be whatever sentence the manager raised, which meant a page
    could only tell "gone" from "refused" by parsing prose -- and the two
    call for opposite behaviour (no retry vs. a retry).
    """

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        client = await _serve(mgr)
        try:
            async with client.ws_connect("/api/control/ws", headers=BEARER) as ws:
                await _until(ws, "init")
                await ws.send_json(
                    {"type": "attach", "ch": 1, "session": "no-such-session"})
                bad = await _until(ws, "attach_error", ch=1)
                assert bad["error"] == channel.MISSING, bad
        finally:
            await client.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# visit: stamped when the tile becomes the focused one
# --------------------------------------------------------------------------- #
def test_a_visit_is_stamped_when_the_tile_takes_focus_not_when_it_attaches(
    home, tmp_path,
):
    """The rail's "마지막 열람" line is about the reader, not the page.

    A ``visit: false`` tile attaches first and ends up focused later, so the
    record must follow the focus. Both edges read the same flag, so the tile
    that never takes focus leaves no record behind when its channel ends.
    """
    _harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        client = await _serve(mgr)
        try:
            quiet = await _live(mgr, "quiet", tmp_path)
            read = await _live(mgr, "read", tmp_path)
            quiet.last_visited_at = None
            read.last_visited_at = None

            async with client.ws_connect("/api/control/ws", headers=BEARER) as ws:
                await _until(ws, "init")
                for ch, name in ((1, "quiet"), (2, "read")):
                    await ws.send_json({
                        "type": "attach", "ch": ch, "session": name,
                        "focused": False, "visit": False,
                    })
                    await _until(ws, "attached", ch=ch)
                    await _until(ws, "init", ch=ch)
                assert quiet.last_visited_at is None, (
                    "attaching recorded a visit before anybody read the tile")
                assert read.last_visited_at is None

                await ws.send_json({"type": "focus", "ch": 2, "focused": True})
                for _ in range(100):
                    if read.last_visited_at is not None:
                        break
                    await asyncio.sleep(0.05)
                assert read.last_visited_at is not None, (
                    "the focused tile's visit was not recorded")
                assert quiet.last_visited_at is None, (
                    "focusing one tile visited every tile on the canvas")
                stamped = read.last_visited_at

                # Leaving focus does not end the visit; its channel ending
                # does, and that is the later of the two edges.
                await ws.send_json({"type": "focus", "ch": 2, "focused": False})
                await asyncio.sleep(0.2)
                assert read.last_visited_at == stamped, (
                    "losing focus closed the visit; a tile the reader comes "
                    "back to would then look untouched for the rest of it")
            # The channel is gone with the socket; the closing stamp is read
            # below on the session's own clock.
            await asyncio.sleep(0.3)
            assert read.last_visited_at is not None
            assert quiet.last_visited_at is None, (
                "the tile that never took focus left a visit record")
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_plain_attach_still_stamps_on_both_edges(home, tmp_path, monkeypatch):
    """The control for the test above: nothing changed for the terminal.

    ``claunch attach`` and the session screen's own socket send no options,
    so they must keep the behaviour they had -- a visit on the way in, and
    another on the way out.

    The stamps come from a clock the test sets (claunch-gkdp7): the session
    stamps with the wall clock cut to seconds, and this host's
    ``time.time()`` steps back 0.55-0.61 s about every 32 s, so the stamp on
    the way out could read a second before the one on the way in.
    """
    _harness()
    wall = ["2026-11-27T05:00:00+00:00"]
    monkeypatch.setattr(session_mod, "_utcnow", lambda: wall[0])

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        client = await _serve(mgr)
        try:
            session = await _live(mgr, "s1", tmp_path)
            session.last_visited_at = None
            ws = await client.ws_connect("/api/sessions/s1/ws", headers=BEARER)
            await _until(ws, "init")
            assert session.last_visited_at is not None, (
                "a plain attach no longer records a visit on the way in")
            assert session.last_visited_at == "2026-11-27T05:00:00+00:00"
            wall[0] = "2026-11-27T05:00:07+00:00"
            await ws.close()
            for _ in range(100):
                if session.viewers() == 0:
                    break
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.1)
            assert session.last_visited_at == "2026-11-27T05:00:07+00:00", (
                "a plain attach no longer records a visit on the way out")
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the budget and the number the page sizes it from
# --------------------------------------------------------------------------- #
def test_the_daemon_reports_the_channel_budget(home, tmp_path):
    """``Tmax`` is ``max_channels - 1 - 2`` on the page (contract 2.1).

    The page computes that, but it must not compute it from a number it
    guessed: a daemon carrying more channels should get a canvas that can use
    them, so the count comes from the daemon.
    """

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        client = await _serve(mgr)
        try:
            body = await (await client.get("/api/daemon", headers=BEARER)).json()
            assert body["max_channels"] == channel.MAX_CHANNELS
        finally:
            await client.close()

    asyncio.run(run())


def test_the_seventeenth_channel_is_refused_by_the_budget_not_a_state_changer(
    home, tmp_path,
):
    """Contract 2.1: 예산 초과는 attach 전에 LRU로 처리한다.

    The page is what keeps within its budget, so the socket's own ceiling
    must stay a backstop: a distinct refusal, not one the canvas would read as
    a state transition. What this pins is that the two refusals stay apart --
    the ceiling names the count, ``held`` and ``missing`` name a state.
    """
    _harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        client = await _serve(mgr)
        try:
            await _live(mgr, "s1", tmp_path)
            async with client.ws_connect("/api/control/ws", headers=BEARER) as ws:
                await _until(ws, "init")
                for ch in range(channel.MAX_CHANNELS):
                    await ws.send_json({
                        "type": "attach", "ch": ch, "session": "s1",
                        "focused": False, "visit": False,
                    })
                    await _until(ws, "attached", ch=ch)
                await ws.send_json({
                    "type": "attach", "ch": channel.MAX_CHANNELS, "session": "s1",
                    "focused": False, "visit": False,
                })
                refused = await _until(ws, "attach_error", ch=channel.MAX_CHANNELS)
                assert refused["error"] not in (channel.HELD, channel.MISSING), (
                    "the channel ceiling answers with a state reason, so a "
                    "canvas would draw a stopped tile for a budget problem")
                assert str(channel.MAX_CHANNELS) in refused["error"]
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())
