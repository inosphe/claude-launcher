"""A person's plan action wakes a held session, pinned hold included
(claunch-dwde7).

The plan panel's decide route types a ``[claunch plan]`` block into the
session. A held session's delivery goes through ``queue_message``; a pinned
hold parks it for the person's wake instead of waking, unless the wake is
one a person made. The user's pick in the plan panel is that person's
action, so it ends both an ordinary hold and a pinned one and the block is
typed into the session that comes back.
"""

from __future__ import annotations

import asyncio

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import plan_api
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.plan import store as P
from test_daemon_e2e import _manager

HELD_AT = "2026-12-15T00:00:00+00:00"
OPTS = [{"label": "A", "effect": "fast", "risk": "untested", "recommended": True},
        {"label": "B", "effect": "safe", "risk": "slow"}]
PLAN = {"session": "h0", "by": "h0", "revision": 0, "title": "Ship X",
        "steps": [{"id": "d1", "kind": "decision", "title": "storage", "options": OPTS}]}


class _Back:
    """The live session the fake respawn installs."""

    def __init__(self, name):
        self.sdef = SessionDef(name=name, harness="py")
        self.exited = False
        self.held_at = None
        # _respawned marks a relaunch as a person's; an automatic wake clears it.
        self.resumed_by_human = True
        self.delivered = []

    def queue_delivery(self, text, on_done=None):
        text = text() if callable(text) else text
        if text:
            self.delivered.append(text)
        if on_done:
            on_done(bool(text))
        return True

    async def shutdown(self, grace: float = 5.0):
        return None


@pytest.mark.parametrize("pinned", [False, True], ids=["hold", "pinned"])
def test_a_plan_decision_wakes_a_held_session(home, tmp_path, pinned):
    async def run():
        mgr = _manager()
        markers = {"held_at": HELD_AT}
        if pinned:
            markers["hold_pinned_at"] = HELD_AT
        mgr._retire(SessionDef(name="h0", harness="py", cwd=str(tmp_path)), markers)
        back = _Back("h0")
        respawned = []

        async def fake_respawn(name):
            respawned.append(name)
            return back

        mgr.respawn_async = fake_respawn
        app = web.Application()
        app["manager"] = mgr
        plan_api.install(app, P.PlanStore(tmp_path / "plan.sqlite3"))
        try:
            async with TestClient(TestServer(app)) as client:
                r = await client.post("/api/plan", json=PLAN)
                assert r.status == 200, await r.text()
                r = await client.post("/api/plan/node/d1/decide",
                                      json={"session": "h0", "rev": 1, "choice": "B"})
                assert r.status == 200, await r.text()
                for _ in range(200):
                    if back.delivered:
                        break
                    await asyncio.sleep(0.02)
                assert respawned == ["h0"], "the plan decision did not wake the held session"
                assert back.resumed_by_human is True
                assert len(back.delivered) == 1
                assert back.delivered[0].startswith(plan_api.PREFIX)
                assert 'chose "B"' in back.delivered[0]
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())
