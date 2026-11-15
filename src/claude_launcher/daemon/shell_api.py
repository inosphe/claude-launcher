"""A session's own shell: its output, and the input its agent proposes.

Every session has one shell (``daemon/session_shells.py``, shown in the
session's ``cli`` split pane). The shell runs with the user's privileges, so
an agent's share of it is deliberately two-faced: it may **read** what the
shell printed, and it may **propose** input the user can accept in that
pane. Nothing an agent sends reaches the child except through ``accept``,
which is the user's control, and the route refuses an accept that comes in
shaped like a session's call.

The address is the session: there is no route that reaches a shell by any
other name, which is the whole permission boundary between sessions. A
proposal is owned by the session whose shell it was made in — ``session`` in
the body must be the path's name — so "propose to somebody else's shell" is
not an operation that exists.

  GET  /api/sessions/{name}/shell                     status and read cursor
  GET  /api/sessions/{name}/shell/output?offset=&limit=  output since a cursor
  POST /api/sessions/{name}/shell/nudge               user: wake the session
  GET  /api/sessions/{name}/shell/suggestions?state=  the proposal queue
  POST /api/sessions/{name}/shell/suggestions         propose {session, text, why?}
  POST /api/sessions/{name}/shell/suggestions/{id}/accept   user: type and run
  POST /api/sessions/{name}/shell/suggestions/{id}/reject   user: decline
  POST /api/sessions/{name}/shell/suggestions/{id}/withdraw proposer: take back
  GET  /api/shells/rail                               every existing shell's counters

Every route answers 404 when the session is unknown. Reading a session that
never had a shell is a 404 too — a reader does not conjure a PTY, the
``cli`` pane's viewer does (``ws.session_shell_ws``). ``suggest`` is the one
exception: it creates the session's shell record (not its child) so an agent
can propose before anyone has looked at the pane, which is the order this
feature is normally used in.

Reading is not rate-limited and carries no side effect beyond the cursor: a
reader that fell behind the ring is told how many bytes it missed
(``dropped``) rather than being handed a silent gap (``read_output``).

The cursor is why this module remembers anything at all. An ``offset`` lives
in the reading agent's own context, and a context that was compacted loses
it; the shell keeps the last one (``SessionShell.last_read``), so a read
that names no offset continues from there — only the new output, never the
whole ring again. ``nudge`` is the user's half of that: it types a block
into the session's terminal saying where the unread output starts, because
the session cannot see the pane the user just used.
"""

from __future__ import annotations

import logging
from typing import Optional

from aiohttp import web

log = logging.getLogger(__name__)


async def json_body(request) -> dict:
    """The JSON body, or ``{}`` for an empty one.

    Every route here that changes something takes a JSON object; an empty
    body is the dashboard's accept/reject call, which needs no fields.
    """
    try:
        body = await request.json()
    except (ValueError, UnicodeError):
        body = None
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text='{"error": "body must be a JSON object"}',
                                 content_type="application/json")
    return body


def _session_of(body: dict) -> Optional[str]:
    session = body.get("session")
    return session if isinstance(session, str) and session else None


def _known_session(app, name: str) -> bool:
    """Whether ``name`` is a session this daemon knows (live or held)."""
    try:
        app["manager"].get(name)
        return True
    except Exception:  # noqa: BLE001 -- no such session
        return False


def install(app) -> None:
    shells = app["session_shells"]
    manager = app["manager"]

    def _named(request) -> str:
        """The session the path addresses, refusing one this daemon lacks."""
        name = request.match_info["name"]
        if not _known_session(app, name):
            raise web.HTTPNotFound(
                text='{"error": "no such session"}', content_type="application/json"
            )
        return name

    def _shell(request):
        """The addressed session's existing shell, or a 404."""
        name = _named(request)
        shell = shells.get(name)
        if shell is None:
            raise web.HTTPNotFound(
                text='{"error": "this session has no shell yet"}',
                content_type="application/json",
            )
        return name, shell

    def status(name: str, shell) -> dict:
        pending = shell.suggestions("pending")
        return {
            "id": name,
            "pid": shell.pid,
            "exited": bool(shell.exited),
            "exit_code": shell.exit_code,
            "cols": shell.cols,
            "rows": shell.rows,
            "offset": shell.total,
            #: Where this session next reads by default, and how much it has
            #: not read. Both are the shell's memory, not the caller's.
            "last_read": shell.read_cursor,
            "unread_bytes": shell.unread_bytes,
            "pending": len(pending),
        }

    def _own_session(body: dict, name: str) -> str:
        """The proposing session: the path's session, and nobody else's.

        An agent proposes to the shell of the session it is in; the MCP tool
        and ``claunch shell`` both send ``$CLAUNCH_SESSION``. A body naming a
        different session is refused rather than honoured — that is the
        cross-session boundary, stated once, here.
        """
        session = _session_of(body)
        if session is None:
            raise web.HTTPForbidden(
                text='{"error": "this act belongs to the session whose shell it is (send session)"}',
                content_type="application/json",
            )
        if session != name:
            raise web.HTTPForbidden(
                text='{"error": "a proposal belongs to the session whose shell it is"}',
                content_type="application/json",
            )
        return session

    async def h_status(request):
        name, shell = _shell(request)
        return web.json_response(status(name, shell))

    async def h_output(request):
        _name, shell = _shell(request)
        raw_after = request.query.get("offset")
        raw_limit = request.query.get("limit")
        after: Optional[int] = None
        try:
            if raw_after not in (None, ""):
                after = int(raw_after)
                if after < 0:
                    raise ValueError
            limit = int(raw_limit) if raw_limit not in (None, "") else 64 * 1024
            if limit < 1:
                raise ValueError
        except ValueError:
            return web.json_response(
                {"error": "offset and limit must be non-negative integers"}, status=400
            )
        # No offset: continue from where this session last read, so a caller
        # that lost its cursor (a compacted context) still gets what is new.
        # An explicit offset=0 asks for the whole ring, as it always has.
        if after is None:
            return web.json_response(shell.read_from_last(limit))
        return web.json_response(shell.read_output(after, limit))

    async def h_nudge(request):
        """The user wakes this session and points it at its unread output.

        The session's shell is on the other side of the pane the user is
        looking at, and the session's own terminal is the only channel that
        reaches it — so the block goes there (``Session.deliver``, the same
        path a message takes). A call shaped like a session's is refused:
        an agent that could nudge itself would be sending itself mail, and
        the cursor is advanced by reading, not by this.
        """
        name, shell = _shell(request)
        body = await json_body(request)
        if _session_of(body):
            return web.json_response(
                {"error": "only the user nudges a session's shell"}, status=403
            )
        text = body.get("text")
        if text is not None and not isinstance(text, str):
            return web.json_response({"error": "'text' must be a string"}, status=400)
        try:
            block = shell.nudge_text(text or "")
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        session = manager.get(name)
        delivered = await session.deliver(block)
        return web.json_response({
            "ok": True,
            "delivered": bool(delivered),
            "last_read": shell.read_cursor,
            "unread_bytes": shell.unread_bytes,
        })

    async def h_rail(_request):
        """Every shell that exists, by session — the header's news poll.

        The dashboard's session header has one button per pane, and the
        ``❯ cli`` one lights when this session's shell has something the user
        has not looked at (claunch-z7uo8). That question is asked for the
        whole fleet at once, so it is one route over the registry rather than
        one call per session; a session with no shell simply has no row, and
        reading this never spawns one.
        """
        return web.json_response({"sessions": shells.rail_rows()})

    async def h_suggestions(request):
        _name, shell = _shell(request)
        state = request.query.get("state")
        return web.json_response({"suggestions": shell.suggestions(state or None)})

    async def h_suggest(request):
        name = _named(request)
        body = await json_body(request)
        session = _own_session(body, name)
        # The queue is the daemon's memory, not the child's: proposing before
        # anyone opened the pane is the normal order, so this creates the
        # record. The child still starts with the pane's first viewer.
        shell = shells.get_or_create(name)
        try:
            row = shell.suggest(session, str(body.get("text") or ""),
                                str(body.get("why") or ""))
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"suggestion": row}, status=201)

    async def h_accept(request):
        _name, shell = _shell(request)
        body = await json_body(request)
        if _session_of(body):
            # The user decides; an agent proposing does not carry the right
            # to type. The MCP surface has no tool for this, and the route
            # refuses a session-shaped call for the same reason.
            return web.json_response(
                {"error": "only the user accepts a shell suggestion"}, status=403
            )
        sid = request.match_info["sid"]
        try:
            row = await shell.accept(sid)
        except KeyError:
            return web.json_response({"error": "no such suggestion"}, status=404)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        except RuntimeError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        return web.json_response({"suggestion": row})

    async def h_reject(request):
        _name, shell = _shell(request)
        body = await json_body(request)
        if _session_of(body):
            return web.json_response(
                {"error": "only the user rejects a shell suggestion"}, status=403
            )
        sid = request.match_info["sid"]
        try:
            row = shell.decide(sid, "rejected", "user")
        except KeyError:
            return web.json_response({"error": "no such suggestion"}, status=404)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        return web.json_response({"suggestion": row})

    async def h_withdraw(request):
        name, shell = _shell(request)
        body = await json_body(request)
        session = _own_session(body, name)
        sid = request.match_info["sid"]
        try:
            row = shell.withdraw(sid, session)
        except KeyError:
            return web.json_response({"error": "no such suggestion"}, status=404)
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        return web.json_response({"suggestion": row})

    base = "/api/sessions/{name}/shell"
    r = app.router
    # The rail is plural and GET-only on purpose: it lists the session
    # shells, and the singular "/api/shell..." surface the dashboard CLI tab
    # once shared stays gone (test_the_cli_tab_keeps_no_agent_route). It also
    # cannot live under the session prefix — "/api/sessions/shell" reads as a
    # session named "shell".
    r.add_get("/api/shells/rail", h_rail)
    r.add_get(base, h_status)
    r.add_get(base + "/output", h_output)
    r.add_post(base + "/nudge", h_nudge)
    r.add_get(base + "/suggestions", h_suggestions)
    r.add_post(base + "/suggestions", h_suggest)
    r.add_post(base + "/suggestions/{sid}/accept", h_accept)
    r.add_post(base + "/suggestions/{sid}/reject", h_reject)
    r.add_post(base + "/suggestions/{sid}/withdraw", h_withdraw)
