"""The ``/mcp`` restore wait starts when the boot says a restore is coming
(claunch-g9rgf).

``claunch-164hi`` taught the HTTP MCP endpoint to wait for a session the boot
restore has not adopted yet, instead of answering the 403 a wrong token gets.
The wait asked ``manager.restoring`` -- which was ``_loading``, set as the
first line *inside* the restore. The port is bound before that call
(``__main__._serve``: ``await site.start()`` then ``manager.restore_all_async``),
so a request landing between the two named a session the manager did not hold
while ``restoring`` was still false, and got that 403 after all.

The boot already says a restore is coming before it binds: ``expect_restore()``
raises ``restore_pending``, and the restore's ``finally`` clears it. What is
pinned here:

1. ``manager.restoring`` is true from ``expect_restore()`` -- before any
   restore runs -- and false again once the restore ends;
2. an endpoint wired to that property waits for a session during that window
   instead of refusing it at once, and serves it when it appears;
3. with no restore pending and no restore running, an unknown session is not
   waited for (the wait does not become a blanket delay).
"""

from __future__ import annotations

import asyncio

from claude_launcher.daemon import mcp_endpoint
from claude_launcher.daemon.manager import SessionManager

KEY = "test-daemon-key"


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


def _endpoint(manager: SessionManager, live: dict) -> mcp_endpoint.Endpoint:
    """An endpoint whose session source knows only the name in ``live``."""

    def _source(name: str):
        return ({"MARK": "1"}, "/w") if live.get("name") == name else None

    return mcp_endpoint.Endpoint(
        KEY,
        session_source=_source,
        restoring=lambda: manager.restoring,
        restore_wait=5.0,
    )


def test_restoring_covers_the_window_before_the_restore_runs(home):
    mgr = _manager()
    assert mgr.restoring is False          # control: nothing is coming
    mgr.expect_restore()
    # The boot calls expect_restore() before it binds the port; the restore
    # itself has not started, so _loading is still false here.
    assert mgr._loading is False
    assert mgr.restoring is True
    mgr.restore_pending = False            # what the restore's finally does
    assert mgr.restoring is False


def test_a_request_in_that_window_waits_instead_of_being_refused(home):
    mgr = _manager()
    mgr.expect_restore()
    live: dict = {}
    ep = _endpoint(mgr, live)
    try:
        async def go() -> None:
            waiting = asyncio.create_task(ep._await_restored("s1"))
            await asyncio.sleep(0.1)
            assert not waiting.done()      # still waiting, not refused
            live["name"] = "s1"            # the restore adopted it
            await asyncio.wait_for(waiting, 5.0)

        asyncio.run(go())
    finally:
        ep.pool.shutdown(wait=False)
        ep.long_pool.shutdown(wait=False)


def test_with_no_restore_coming_an_unknown_session_is_not_waited_for(home):
    mgr = _manager()
    live: dict = {}
    ep = _endpoint(mgr, live)
    try:
        async def go() -> float:
            loop = asyncio.get_running_loop()
            started = loop.time()
            await ep._await_restored("s1")     # returns at once: nobody is restoring
            return loop.time() - started

        assert asyncio.run(go()) < 1.0
    finally:
        ep.pool.shutdown(wait=False)
        ep.long_pool.shutdown(wait=False)
