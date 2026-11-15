"""The screen read a stopped canvas tile is filled from.

Contract ``claunch-canvas-view-mode-e6w1s`` 2.7 lists what a screen read must
not do — wake a held session, leave a visit record, count as a focus, touch
the seed or the scrollback limit — and 4절 3b is the stage whose verification
is "라우트 조건 3건 테스트". The route those conditions are about already
existed (``GET /api/sessions/{name}/capture``, ``daemon/api.py``); what these
tests hold still is the surface a canvas tile depends on, so a later change to
the route cannot quietly make a canvas of stopped tiles wake the sessions it
is only supposed to be looking at.

The third condition is stated as a pair because the two are one decision: a
read that wanted history would have to raise the scrollback limit, so the
route asks for the screen only unless the caller says ``history=1``.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from claude_launcher.daemon import api, paths
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.session import DeadSession


#: What a session's log holds. The replay puts it on the screen a capture
#: reads, which is the same path a held session's last picture comes from.
PAINTED = b"hello from the stopped tile\r\n"


def _request(session, name="tile-1", query=None):
    """A request the way a batch drives one: a manager that answers by name."""
    seen = {"wake": [], "get": []}

    class Manager:
        def get(self, wanted):
            seen["get"].append(wanted)
            return session

        def wake(self, *args, **kwargs):
            seen["wake"].append((args, kwargs))
            return True

        wake_soon = wake

    manager = Manager()
    return (
        SimpleNamespace(
            app={"manager": manager},
            match_info={"name": name},
            query=query if query is not None else {},
        ),
        seen,
    )


class RecordingSession:
    """A live-shaped session whose screen reads are counted.

    The real session cannot be built without a PTY, and what these tests ask
    is what the *route* does with one — so the session records the calls the
    conditions name (``note_visit``, ``set_viewer_focused``, ``wake``) and the
    route must make none of them.
    """

    def __init__(self):
        self.calls = []
        self.held_at = None
        self.screen = self

    # what the route reads
    def capture(self, *, history=False):
        self.calls.append(("capture", history))
        return ["first line", "second line"]

    def cursor(self):
        return (4, 7)

    def status(self):
        return "idle"

    async def screen_synced(self):
        self.calls.append("screen_synced")

    # the calls the conditions forbid
    def note_visit(self):
        self.calls.append("note_visit")

    def set_viewer_focused(self, viewer, focused):
        self.calls.append(("set_viewer_focused", focused))


def test_a_held_session_answers_from_its_log_and_stays_held():
    """A read of a held session is its last picture, and the hold survives it.

    A held session is a retired record: the program is gone and
    ``DeadSession.capture`` replays the raw log. So the read must answer with
    what the session last painted, leave ``held_at`` where it was, and never
    reach the manager's waking verbs.
    """
    log = paths.session_log("tile-held")
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_bytes(PAINTED)

    held = DeadSession(SessionDef(name="tile-held"), held_at="2026-11-16T00:00:00Z")
    request, seen = _request(held, name="tile-held")
    response = asyncio.run(api.h_session_capture(request))

    assert "hello from the stopped tile" in response.text
    assert held.held_at == "2026-11-16T00:00:00Z", "the read let go of the hold"
    assert seen["wake"] == [], "a screen read woke the session it was reading"
    assert seen["get"] == ["tile-held"]


def test_a_capture_leaves_no_visit_record():
    """Looking at a tile is not somebody having visited the session."""
    session = RecordingSession()
    request, _ = _request(session)
    asyncio.run(api.h_session_capture(request))

    assert session.calls[0] == "screen_synced", session.calls
    assert ("capture", False) in session.calls
    assert "note_visit" not in session.calls, (
        "the capture recorded a visit; a tile polling every few seconds would "
        "then keep every session on the canvas looking freshly visited"
    )
    assert session.calls.index("screen_synced") < session.calls.index(
        ("capture", False)
    ), "the capture ran before the grid caught up with the bytes received"


def test_a_capture_counts_as_no_focus_and_asks_for_no_history():
    """No focus is taken, and the read is the screen rather than the scrollback."""
    session = RecordingSession()
    request, _ = _request(session, query={"format": "json"})
    response = asyncio.run(api.h_session_capture(request))

    body = json.loads(response.text)
    assert body["lines"] == ["first line", "second line"]
    assert body["cursor"] == {"x": 4, "y": 7}
    assert body["status"] == "idle"
    assert [call for call in session.calls
            if isinstance(call, tuple) and call[0] == "set_viewer_focused"] == [], (
        "the read took a focus, so a page nobody is watching would count as a "
        "focused viewer of every session on the canvas"
    )
    assert ("capture", False) in session.calls, (
        "the read asked for history; the scrollback limit belongs to the "
        "session's own construction"
    )
