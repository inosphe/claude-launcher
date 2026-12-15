"""The daemon end of forwarded MCP tool calls (claunch-2tt2r.1, stage 2).

``claunch mcp`` (the stdio server Claude Code spawns per session) sends the
tools in :data:`mcp_forward.FORWARD` here instead of running them itself. One
call is one envelope::

    POST /api/mcp/call  {protocol, session, token, connection_id, env_id,
                         cwd, call_id, msg}

``msg`` is the JSON-RPC ``tools/call`` request as the host sent it, and the
answer is the JSON-RPC response the stdio server would have written. The
envelope is checked in this order, and a refused one runs nothing:

1. ``protocol`` in :data:`mcp_forward.SUPPORTED` -- else 409 ``protocol``.
2. ``token`` is ``session``'s (:func:`mcp_forward.token_matches`) -- else
   403. The token stops attribution errors, not deliberate impersonation
   (see :mod:`claude_launcher.mcp_forward`).
3. the tool is in :data:`mcp_forward.FORWARD` -- else 400 ``not-forwarded``.
4. ``env_id`` names a snapshot this ``session`` uploaded (``POST
   /api/mcp/env``) -- else 409 ``env``, the same answer for a snapshot that
   does not exist and one that belongs to another session.
5. the snapshot's launcher home and instance match the daemon's
   (:func:`mcp_forward.instance_mismatch`) -- else 409 ``instance``.

The proxy answers 403 and every 409 by running the call locally, as it
would have before stage 2.

The call runs on a pool of its own (:data:`pool_size`; ``min(32, cores + 4)``
as in 397do DESIGN section 3) inside
:func:`request_context.call_scope` and :func:`request_context.bind` with
the caller's session, cwd and environment snapshot. At most
:data:`PER_SESSION` calls of one session run at once; a further call waits
for a slot on the loop, up to :data:`QUEUE_TIMEOUT` seconds, without holding
a worker. An exception outside the tools' own error types is answered as
JSON-RPC ``-32603`` and written to the session's ``mcp-server.log``. The
daemon keeps running; in the stdio server the same exception ends the
process (``mcp_rpc.Server.serve``).

Connections: the proxy posts a heartbeat (``POST /api/mcp/beat``) every
:data:`mcp_forward.HEARTBEAT_INTERVAL` seconds while it has forwarded
anything, and ``POST /api/mcp/close`` when its stdin closes. A connection
with no heartbeat for :data:`mcp_forward.HEARTBEAT_GRACE` seconds is treated
as gone: every call it has in flight gets its cancel event set
(``mcp_rpc.cancel_event``), the same signal a host's
``notifications/cancelled`` gives. When a session has no connection left,
its snapshots are discarded.

Environment snapshots (397do DESIGN ADDENDUM A6) are kept in memory only,
keyed ``(session, sha256)``. No log line, error text or answer of this
module carries a snapshot's values or its variable names; a snapshot is
named by the first 8 characters of its key at most.

The HTTP transport (claunch-2tt2r.2): ``/mcp``
----------------------------------------------

A session whose config names the server as ``{"type": "http", ...}``
(``install.mcp_server_def``, ``daemon.mcp_transport: http``) talks to the
daemon directly, with no ``claunch mcp`` process. The route speaks the
Streamable HTTP transport of MCP in its JSON-response form:

* ``POST /mcp`` carries one JSON-RPC message (or a batch). ``initialize``
  opens an MCP session and the answer carries its id in ``Mcp-Session-Id``;
  every later request must carry that header. A request without it answers
  400 (Claude Code 2.1.332 sends ``server/discover`` before ``initialize``,
  takes the 400 and initializes), a request whose id is unknown, expired or another claunch session's
  answers **404** -- the one status on which Claude Code initializes again
  (claunch-397do.1 measured it: 404 reconnects in the same call, 400 never
  does). A notification answers 202 with no body.
* ``DELETE /mcp`` ends the MCP session named by the header.
* ``GET /mcp`` answers 405: no server-initiated stream is offered, so a tool's
  ``notifications/progress`` is not delivered on this transport.

Who calls: ``X-Claunch-Session: <session>`` and ``Authorization: Bearer
<token>``, the token being :func:`mcp_forward.session_token` of that session
(the daemon puts it in the session's environment as ``CLAUNCH_MCP_TOKEN``,
and the server entry's headers expand ``${CLAUNCH_SESSION}`` and
``${CLAUNCH_MCP_TOKEN}``). A missing header or a token of another session is
refused with 403 before anything runs, and a session the daemon is not
running answers 403 as well. The token stops a session from acting under
another session's name by accident or by reusing another session's
environment; like the stdio proxy's envelope token it does not stop a
process that reads the daemon's token file (see :mod:`mcp_forward`).

The caller's environment and cwd are not sent: they are the ones the daemon
spawned the session with (``session.launch_env`` / ``launch_cwd``, recorded
by ``manager``), looked up through ``session_source``.

MCP sessions are bounded (plan decision d-expiry): at most
:data:`MAX_MCP_SESSIONS` per claunch session (opening one more drops the one
used least recently), none idle longer than :data:`MCP_SESSION_IDLE`
seconds, and all of a claunch session's go when it ends
(:meth:`Endpoint.forget_session`). A dropped one answers 404 like one that
never existed, so the client initializes again.

Long waits (:data:`LONG_TOOLS`) run on a pool of their own
(:data:`LONG_POOL_SIZE` workers, :data:`PER_SESSION_LONG` per session), so a
session sitting in ``wait`` neither takes a worker from short calls nor
holds the event loop: every call runs in an executor and the loop only
awaits it.

While the daemon is down a call fails at once with a connection error
(ECONNREFUSED) and Claude Code does not retry it. The first call after the
daemon is back carries an id the new daemon never issued, gets 404, and the
client initializes again (claunch-397do.1, scenario ``down``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Dict, Mapping, Optional, Set, Tuple

from .. import mcp_forward, request_context

log = logging.getLogger(__name__)

#: Calls of one session that run at once; further calls wait for a slot.
PER_SESSION = 4
#: Seconds a call waits for its session's slot before it is refused (503).
QUEUE_TIMEOUT = 30.0
#: Snapshots one session may hold at once; the oldest goes first.
MAX_SNAPSHOTS_PER_SESSION = 8

#: The HTTP transport's route (claunch-2tt2r.2).
HTTP_PATH = "/mcp"
#: The header naming the claunch session a ``/mcp`` request acts for.
SESSION_HEADER = "X-Claunch-Session"
#: The Streamable HTTP session header.
MCP_SESSION_HEADER = "Mcp-Session-Id"
#: MCP sessions one claunch session may hold; one more drops the least recently used.
MAX_MCP_SESSIONS = 4
#: Seconds an MCP session may go unused before it is dropped.
MCP_SESSION_IDLE = 3600.0
#: Seconds between two passes of the idle sweep.
MCP_SWEEP_INTERVAL = 60.0
#: Seconds one ``/mcp`` request waits for a session the boot restore has not
#: adopted yet (claunch-164hi). The daemon binds its port before its fleet is
#: restored, and the restore costs about a second per adopted session, so a
#: request that lands in that window names a session the manager does not hold
#: yet. It used to be refused with the same 403 a wrong token gets -- a
#: permanent-looking auth failure for a transient state. It waits for that one
#: session instead; a session still missing afterwards gets a retryable 503.
RESTORE_WAIT_SECONDS = 120.0
#: How often the wait above asks the manager again.
RESTORE_POLL_SECONDS = 0.2
#: Tools that may hold their worker for minutes: they run on :attr:`Endpoint.long_pool`.
LONG_TOOLS = frozenset({"wait", "await_connect", "timer", "await_daemon_restart",
                        "flow_report", "next"})
#: Workers of the long-wait pool, for every session together.
LONG_POOL_SIZE = 64
#: Long waits of one session that run at once; a further one waits for a slot.
PER_SESSION_LONG = 2
#: Longest tool name, claunch session and whole note a slow-request line carries
#: from one ``/mcp`` request (claunch-lrt95.12); a longer value is cut.
NOTE_NAME_MAX = 64
NOTE_MAX = 256
#: Messages of one batch the note names; the rest are counted (``+n``).
NOTE_MESSAGES_MAX = 8


def slow_note(headers: Mapping[str, str], body) -> str:
    """What the slow-request line says about one ``POST /mcp`` (claunch-lrt95.12).

    ``mcp=<method>[:<tool>][[long]]`` for every message of the body (a batch is
    ``batch(n)[...]`` with at most :data:`NOTE_MESSAGES_MAX` named, then ``+n``) and
    ``session=<the X-Claunch-Session header>``. Only the method and a
    ``tools/call``'s ``params.name`` are read: never ``arguments``. The session
    is the header as sent, read before the token is checked, so it names who
    claimed the call. ``[long]`` marks a tool in :data:`LONG_TOOLS`, whose slow
    request is a wait the client asked for. Every value is cut to
    :data:`NOTE_NAME_MAX` characters and the whole note to :data:`NOTE_MAX`.
    """
    def cut(value, limit=NOTE_NAME_MAX) -> str:
        text = "".join(str(value).split())
        return text if len(text) <= limit else text[:limit - 1] + "~"

    messages = body if isinstance(body, list) else [body]
    parts = []
    for msg in messages[:NOTE_MESSAGES_MAX]:
        if not isinstance(msg, Mapping):
            parts.append("?")
            continue
        method = cut(msg.get("method") or "?")
        if msg.get("method") == "tools/call":
            params = msg.get("params")
            name = params.get("name") if isinstance(params, Mapping) else None
            tool = cut(name or "?")
            method += ":" + tool + ("[long]" if str(name) in LONG_TOOLS else "")
        parts.append(method)
    if len(messages) > NOTE_MESSAGES_MAX:
        parts.append("+%d" % (len(messages) - NOTE_MESSAGES_MAX))
    listed = ",".join(parts)
    if isinstance(body, list):
        listed = "batch(%d)[%s]" % (len(messages), listed)
    session = cut(headers.get(SESSION_HEADER) or "-")
    note = "mcp=%s session=%s" % (listed, session)
    return note if len(note) <= NOTE_MAX else note[:NOTE_MAX - 1] + "~"


#: The 403 a ``/mcp`` request without a valid session and token gets.
HTTP_REFUSAL = ("claunch가 띄운 세션에서만 연결된다(CLAUNCH_SESSION·CLAUNCH_MCP_TOKEN 필요): "
                "the request must carry X-Claunch-Session and Authorization: Bearer "
                "<that session's CLAUNCH_MCP_TOKEN>")


def pool_size(configured: int = 0) -> int:
    """Workers for the MCP pool: ``configured``, else cores + 4 up to 32."""
    if configured and configured > 0:
        return int(configured)
    return min(32, (os.cpu_count() or 1) + 4)


class EndpointError(Exception):
    """An envelope this endpoint refuses. ``code`` is the proxy's cue."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass
class _McpSession:
    """One MCP session of the HTTP transport."""

    id: str
    session: str
    created: float
    last_used: float
    calls: Dict[object, threading.Event] = field(default_factory=dict)


@dataclass
class _Connection:
    session: str
    last_beat: float
    calls: Dict[str, threading.Event] = field(default_factory=dict)


class Endpoint:
    """The state behind the routes: snapshots, connections, the pool.

    ``key`` is the daemon's API token, from which session tokens are derived.
    ``daemon_env`` answers the daemon's own environment for the instance
    check (``os.environ`` in the daemon, a dict in tests). ``server`` returns
    the merged MCP server; it is imported on first use, because importing
    every tool module is not free and a daemon that is never sent a call
    should not pay for it.
    """

    def __init__(self, key: str, *, daemon_env: Optional[Callable[[], Mapping[str, str]]] = None,
                 server: Optional[Callable[[], object]] = None, workers: int = 0,
                 clock: Callable[[], float] = time.monotonic,
                 session_source: Optional[Callable[[str], Optional[Tuple[Mapping[str, str], str]]]] = None,
                 restoring: Optional[Callable[[], bool]] = None,
                 restore_wait: float = RESTORE_WAIT_SECONDS,
                 on_initialized: Optional[Callable[[str], None]] = None) -> None:
        self.key = key
        self._daemon_env = daemon_env or (lambda: os.environ)  # mcp-env: process-global the daemon's own home and instance, compared against the caller's
        self._server = server
        self._clock = clock
        self._lock = threading.Lock()
        self._snapshots: Dict[Tuple[str, str], Dict[str, str]] = {}
        self._connections: Dict[str, _Connection] = {}
        #: Per-claunch-session MCP surface observations for the detail panel:
        #: which mode (legacy/eco) answered tools/list, the size and estimated
        #: tokens of that list, and how many times its fingerprint changed.
        self._surface_stats: Dict[str, Dict[str, object]] = {}
        self._slots: Dict[str, asyncio.Semaphore] = {}
        self._long_slots: Dict[str, asyncio.Semaphore] = {}
        self._mcp: Dict[str, _McpSession] = {}
        self.session_source = session_source
        self.restoring = restoring
        self.restore_wait = float(restore_wait)
        self.on_initialized = on_initialized
        self.pool = ThreadPoolExecutor(max_workers=pool_size(workers), thread_name_prefix="mcp")
        self.long_pool = ThreadPoolExecutor(max_workers=LONG_POOL_SIZE, thread_name_prefix="mcp-long")

    # ------------------------------------------------------------ checks
    def _check(self, body: Mapping) -> str:
        if not isinstance(body, Mapping):
            raise EndpointError(400, "bad-request", "body must be a JSON object")
        if body.get("protocol") not in mcp_forward.SUPPORTED:
            raise EndpointError(409, "protocol",
                                f"claunch mcp proxy protocol {body.get('protocol')!r} is not "
                                f"supported by this daemon {list(mcp_forward.SUPPORTED)}")
        session = str(body.get("session") or "").strip()
        if not mcp_forward.token_matches(self.key, session, str(body.get("token") or "")):
            # The token value is never repeated back, nor is the expected one.
            raise EndpointError(403, "token", f"the MCP token does not belong to session {session!r}")
        return session

    # ------------------------------------------------------------ snapshots
    def put_env(self, body: Mapping) -> dict:
        session = self._check(body)
        env = body.get("env")
        if not isinstance(env, Mapping):
            raise EndpointError(400, "bad-request", "env must be a JSON object")
        env = mcp_forward.plain_env(env)
        digest = mcp_forward.env_hash(env)
        with self._lock:
            mine = [k for k in self._snapshots if k[0] == session]
            if (session, digest) not in self._snapshots and len(mine) >= MAX_SNAPSHOTS_PER_SESSION:
                del self._snapshots[mine[0]]
            self._snapshots[(session, digest)] = env
        return {"env_id": digest}

    def _env(self, session: str, env_id: str) -> Dict[str, str]:
        with self._lock:
            env = self._snapshots.get((session, env_id))
        if env is None:
            raise EndpointError(409, "env", f"environment snapshot {mcp_forward.short(env_id)!r} "
                                            f"is not known for session {session!r}; upload it again")
        return env

    def snapshot_count(self, session: Optional[str] = None) -> int:
        with self._lock:
            return sum(1 for k in self._snapshots if session is None or k[0] == session)

    # ------------------------------------------------------------ connections
    def beat(self, body: Mapping) -> dict:
        session = self._check(body)
        conn = str(body.get("connection_id") or "")
        if not conn:
            raise EndpointError(400, "bad-request", "connection_id is required")
        with self._lock:
            entry = self._connections.get(conn)
            if entry is None or entry.session != session:
                entry = self._connections[conn] = _Connection(session, self._clock())
            entry.last_beat = self._clock()
        return {"ok": True}

    def close(self, body: Mapping) -> dict:
        session = self._check(body)
        self._drop(str(body.get("connection_id") or ""), session)
        return {"ok": True}

    def cancel(self, body: Mapping) -> dict:
        session = self._check(body)
        conn = str(body.get("connection_id") or "")
        call_id = str(body.get("call_id") or "")
        with self._lock:
            entry = self._connections.get(conn)
            event = entry.calls.get(call_id) if entry and entry.session == session else None
        if event is not None:
            event.set()
        return {"cancelled": event is not None}

    def _drop(self, conn: str, session: str) -> None:
        with self._lock:
            entry = self._connections.get(conn)
            if entry is None or entry.session != session:
                return
            del self._connections[conn]
            events = list(entry.calls.values())
            if not any(c.session == session for c in self._connections.values()):
                for k in [k for k in self._snapshots if k[0] == session]:
                    del self._snapshots[k]
        for event in events:
            event.set()

    def sweep(self) -> int:
        """Drop connections past the heartbeat grace; returns how many."""
        now = self._clock()
        with self._lock:
            lapsed = [(c, e.session) for c, e in self._connections.items()
                      if now - e.last_beat > mcp_forward.HEARTBEAT_GRACE]
        for conn, session in lapsed:
            self._drop(conn, session)
        if lapsed:
            log.info("mcp: %d connection(s) lapsed; their calls were cancelled", len(lapsed))
        return len(lapsed)

    def forget_session(self, session: str) -> None:
        """The session ended: drop its connections and snapshots."""
        with self._lock:
            conns = [c for c, e in self._connections.items() if e.session == session]
        for conn in conns:
            self._drop(conn, session)
        with self._lock:
            for k in [k for k in self._snapshots if k[0] == session]:
                del self._snapshots[k]
            self._surface_stats.pop(session, None)
            ended = [m for m in self._mcp.values() if m.session == session]
            for m in ended:
                del self._mcp[m.id]
        for m in ended:
            for event in m.calls.values():
                event.set()

    # ------------------------------------------------------------ calls
    def prepare(self, body: Mapping) -> dict:
        """Every check of a call, without running it. Returns the parts."""
        session = self._check(body)
        msg = body.get("msg")
        if not isinstance(msg, Mapping) or msg.get("method") != "tools/call":
            raise EndpointError(400, "bad-request", "msg must be a tools/call request")
        tool = str((msg.get("params") or {}).get("name") or "")
        if tool not in mcp_forward.FORWARD:
            raise EndpointError(400, "not-forwarded", f"tool {tool!r} is not run by the daemon")
        env = self._env(session, str(body.get("env_id") or ""))
        mismatch = mcp_forward.instance_mismatch(env, self._daemon_env())
        if mismatch:
            raise EndpointError(409, "instance",
                                "the caller's launcher home or daemon instance differs from this "
                                f"daemon's ({', '.join(mismatch)}); run the call locally")
        cwd = str(body.get("cwd") or "")
        if not cwd:
            raise EndpointError(400, "bad-request", "cwd is required")
        return {"session": session, "cwd": cwd, "env": env, "msg": dict(msg), "tool": tool,
                "connection_id": str(body.get("connection_id") or ""),
                "call_id": str(body.get("call_id") or "")}

    def run(self, call: Mapping) -> dict:
        """Run one prepared call on this thread; returns the JSON-RPC response."""
        cancel = threading.Event()
        conn, call_id = call["connection_id"], call["call_id"]
        with self._lock:
            entry = self._connections.get(conn)
            if entry is None or entry.session != call["session"]:
                entry = self._connections[conn] = _Connection(call["session"], self._clock())
            if call_id:
                entry.calls[call_id] = cancel
        ctx = request_context.RequestContext(session=call["session"], cwd=call["cwd"],
                                             env=call["env"], connection_id=conn)
        try:
            return self.execute(ctx, call["msg"], cancel, call["tool"])
        finally:
            with self._lock:
                entry = self._connections.get(conn)
                if entry is not None and entry.calls.get(call_id) is cancel:
                    del entry.calls[call_id]

    def execute(self, ctx: request_context.RequestContext, msg: Mapping,
                cancel: Optional[threading.Event] = None, tool: str = "") -> Optional[dict]:
        """Answer one JSON-RPC message as ``ctx``'s call, on this thread.

        Shared by the envelope route and ``/mcp``. An exception outside the
        tools' error types is answered as ``-32603``; the daemon keeps running.
        """
        from .. import mcp_rpc

        msg = dict(msg)
        server = self._server() if self._server is not None else _merged_server()
        with request_context.call_scope(), request_context.bind(ctx):
            mcp_rpc._current.cancel = cancel or threading.Event()
            mcp_rpc._current.progress = None
            try:
                answer = server.handle(msg)
                if msg.get("method") == "tools/list" and isinstance(answer, dict):
                    self._observe_tools_list(server, ctx.session, answer)
                return answer
            except BaseException:  # noqa: BLE001 -- one call's bug, not the daemon's
                mcp_rpc._record_crash(getattr(server, "name", "claunch"), msg)
                log.exception("mcp: %s crashed for session %s", tool or msg.get("method"), ctx.session)
                return {"jsonrpc": "2.0", "id": msg.get("id"),
                        "error": {"code": -32603,
                                  "message": f"internal error in tool {tool!r}; "
                                             "see the session's mcp-server.log"}}
            finally:
                mcp_rpc._current.cancel = None
                mcp_rpc._current.progress = None

    def _observe_tools_list(self, server: object, session: str, answer: Mapping) -> None:
        """Record what one session's MCP connection was just offered.

        The server's ``current_surface`` says which list answered; the tools
        it carries are the legacy list or the eco pair. ``invalidations``
        counts tools/list answers whose serialized fingerprint differs from
        what the session last saw — the change of the tools array that makes
        a client's prompt-cache prefix differ.
        """
        from .. import mcp_surface

        result = answer.get("result")
        tools = result.get("tools") if isinstance(result, Mapping) else None
        if not isinstance(tools, list):
            return
        surface_fn = getattr(server, "current_surface", None)
        try:
            surface = surface_fn() if surface_fn is not None else mcp_surface.LEGACY
        except Exception:  # noqa: BLE001 -- a bad surface callback must not fail the list
            surface = mcp_surface.LEGACY
        if surface not in mcp_surface._SURFACES:
            surface = mcp_surface.LEGACY
        measured = mcp_surface.metrics(tools)
        with self._lock:
            prev = self._surface_stats.get(session)
            invalidations = 0 if prev is None else int(prev["invalidations"]) + (
                1 if prev.get("fingerprint") != measured["fingerprint"] else 0
            )
            self._surface_stats[session] = {
                "mode": surface,
                "tools": measured["tools"],
                "chars": measured["chars"],
                "tokens": measured["tokens"],
                "fingerprint": measured["fingerprint"],
                "listings": 1 if prev is None else int(prev["listings"]) + 1,
                "invalidations": invalidations,
            }

    def surface_stats(self, session: str) -> Optional[Dict[str, object]]:
        """What this endpoint last offered ``session`` on tools/list, or None."""
        with self._lock:
            entry = self._surface_stats.get(session)
        if entry is None:
            return None
        out = {k: v for k, v in entry.items() if k != "fingerprint"}
        out["connected"] = self.mcp_session_count(session) > 0
        return out

    async def call(self, body: Mapping) -> dict:
        """Check, wait for the session's slot on the loop, run on the pool."""
        call = self.prepare(body)
        slot = self._slots.setdefault(call["session"], asyncio.Semaphore(PER_SESSION))
        try:
            await asyncio.wait_for(slot.acquire(), QUEUE_TIMEOUT)
        except asyncio.TimeoutError:
            raise EndpointError(503, "busy", f"session {call['session']!r} already has "
                                             f"{PER_SESSION} calls running; waited {QUEUE_TIMEOUT:g}s")
        try:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(self.pool, self.run, call)
        finally:
            slot.release()

    # ------------------------------------------------------------ HTTP transport
    def http_session(self, headers: Mapping[str, str]) -> str:
        """The claunch session a ``/mcp`` request acts for, or 403."""
        session = str(headers.get(SESSION_HEADER) or "").strip()
        auth = str(headers.get("Authorization") or "")
        token = auth[7:].strip() if auth.startswith("Bearer ") else ""
        if not session or not token or not mcp_forward.token_matches(self.key, session, token):
            # Neither token is repeated back.
            raise EndpointError(403, "token", HTTP_REFUSAL)
        return session

    def caller(self, session: str, mcp_id: str) -> request_context.RequestContext:
        """The request context of ``session``: the env and cwd it was spawned with."""
        found = self.session_source(session) if self.session_source is not None else None
        if not found:
            raise EndpointError(403, "session", f"session {session!r} is not running on this "
                                                "daemon; " + HTTP_REFUSAL)
        env, cwd = found
        return request_context.RequestContext(session=session, cwd=str(cwd or ""),
                                              env=dict(env), connection_id=mcp_id)

    def open_mcp_session(self, session: str) -> str:
        """A new MCP session id for ``session``; drops the least recently used past the cap."""
        now = self._clock()
        mcp_id = uuid.uuid4().hex
        with self._lock:
            mine = sorted((m for m in self._mcp.values() if m.session == session),
                          key=lambda m: m.last_used)
            dropped = mine[:max(0, len(mine) - MAX_MCP_SESSIONS + 1)]
            for m in dropped:
                del self._mcp[m.id]
            self._mcp[mcp_id] = _McpSession(mcp_id, session, now, now)
        for m in dropped:
            for event in m.calls.values():
                event.set()
        if dropped:
            log.info("mcp: session %s is at %d MCP sessions; dropped %d least recently used",
                     session, MAX_MCP_SESSIONS, len(dropped))
        return mcp_id

    def mcp_session(self, session: str, mcp_id: str) -> _McpSession:
        """The live MCP session ``mcp_id`` of ``session`` (marked used now), or 404."""
        now = self._clock()
        with self._lock:
            entry = self._mcp.get(mcp_id)
            if entry is not None and now - entry.last_used > MCP_SESSION_IDLE:
                del self._mcp[mcp_id]
                entry = None
            if entry is None or entry.session != session:
                # Another session's id answers like one that never existed.
                raise EndpointError(404, "mcp-session",
                                    f"MCP session {mcp_id[:8]!r} is not known to this daemon; "
                                    "initialize again")
            entry.last_used = now
            return entry

    def end_mcp_session(self, session: str, mcp_id: str) -> None:
        entry = self.mcp_session(session, mcp_id)
        with self._lock:
            self._mcp.pop(entry.id, None)
        for event in entry.calls.values():
            event.set()

    def sweep_mcp(self) -> int:
        """Drop MCP sessions idle past :data:`MCP_SESSION_IDLE`; returns how many."""
        now = self._clock()
        with self._lock:
            lapsed = [m for m in self._mcp.values() if now - m.last_used > MCP_SESSION_IDLE]
            for m in lapsed:
                del self._mcp[m.id]
        for m in lapsed:
            for event in m.calls.values():
                event.set()
        if lapsed:
            log.info("mcp: %d idle MCP session(s) dropped", len(lapsed))
        return len(lapsed)

    def mcp_session_count(self, session: Optional[str] = None) -> int:
        with self._lock:
            return sum(1 for m in self._mcp.values() if session is None or m.session == session)

    def mcp_idle_seconds(self, session: str) -> Optional[float]:
        """Seconds since ``session`` last used ``/mcp`` here, or ``None``.

        ``None`` means this daemon holds no live MCP session for ``session``
        -- either the harness never initialized one or the idle sweep
        (:data:`MCP_SESSION_IDLE`) dropped it, which is itself proof it has not
        been used for longer than :data:`MCP_SESSION_IDLE`.

        The cflow2 clock reads this to tell a driver that is merely busy from
        one whose MCP connection is broken: a typed notice arriving proves the
        channel to the terminal, not the driver's ability to answer
        (claunch-5qb5u). Read with this endpoint's own clock, so the value is
        an age and the caller never mixes clock domains.
        """
        now = self._clock()
        with self._lock:
            used = [m.last_used for m in self._mcp.values() if m.session == session]
        return now - max(used) if used else None

    async def _await_restored(self, session: str) -> None:
        """Wait out a boot restore that has not adopted ``session`` yet.

        The daemon binds its port before its fleet is restored (about a second
        per adopted session), so the first requests after a restart name
        sessions the manager does not hold yet. Without this, those requests
        get the 403 a wrong token gets, and the harness reads a transient
        state as a permanent auth failure and stops for the session
        (claunch-164hi). This waits for **that** session, off the loop, and
        only while the manager says it is restoring.

        A session still missing when the wait runs out gets 503 -- retryable,
        and honest about what is happening -- never the 403.
        """
        if self.session_source is None or self.restoring is None:
            return
        if not self.restoring() or self.session_source(session) is not None:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.restore_wait
        while loop.time() < deadline:
            await asyncio.sleep(RESTORE_POLL_SECONDS)
            if self.session_source(session) is not None:
                return
            if not self.restoring():
                break
        if self.session_source(session) is None:
            raise EndpointError(503, "restoring",
                                f"session {session!r} is still being restored after a daemon "
                                "restart; this request may be retried")

    async def http_post(self, headers: Mapping[str, str], body) -> Tuple[int, object, Dict[str, str]]:
        """Answer one ``POST /mcp``: ``(status, JSON body or None, extra headers)``."""
        session = self.http_session(headers)
        await self._await_restored(session)
        messages = body if isinstance(body, list) else [body]
        if not messages or not all(isinstance(m, Mapping) for m in messages):
            raise EndpointError(400, "bad-request", "body must be a JSON-RPC message or a batch")
        extra: Dict[str, str] = {}
        if any(m.get("method") == "initialize" for m in messages):
            if len(messages) != 1:
                raise EndpointError(400, "bad-request", "initialize must be sent alone")
            ctx = self.caller(session, "")
            mcp_id = self.open_mcp_session(session)
            ctx = request_context.RequestContext(session=ctx.session, cwd=ctx.cwd, env=ctx.env,
                                                 connection_id=mcp_id)
            extra[MCP_SESSION_HEADER] = mcp_id
            loop = asyncio.get_running_loop()
            answer = await loop.run_in_executor(self.pool, self.execute, ctx, messages[0])
            return 200, answer, extra
        mcp_id = str(headers.get(MCP_SESSION_HEADER) or "").strip()
        if not mcp_id:
            raise EndpointError(400, "bad-request", f"{MCP_SESSION_HEADER} is required after initialize")
        entry = self.mcp_session(session, mcp_id)
        ctx = self.caller(session, mcp_id)
        answers = [a for a in await asyncio.gather(*(self._http_one(entry, ctx, m) for m in messages))
                   if a is not None]
        if not answers:
            return 202, None, extra
        return 200, (answers if isinstance(body, list) else answers[0]), extra

    async def _http_one(self, entry: _McpSession, ctx: request_context.RequestContext,
                        msg: Mapping) -> Optional[dict]:
        method = msg.get("method")
        msg_id = msg.get("id")
        if method == "notifications/initialized":
            # The host finished its handshake: the session's opening may go out
            # (claunch-xixag). The stdio server posts this to the daemon
            # (mcp_ready.announce); here the daemon is the one told.
            if self.on_initialized is not None:
                try:
                    self.on_initialized(entry.session)
                except Exception:  # noqa: BLE001 -- the opening's wait is bounded
                    log.debug("mcp: could not note %s ready", entry.session, exc_info=True)
            return None
        if method == "notifications/cancelled":
            request_id = (msg.get("params") or {}).get("requestId")
            with self._lock:
                event = entry.calls.get(request_id) if isinstance(request_id, (str, int)) else None
            if event is not None:
                event.set()
            return None
        loop = asyncio.get_running_loop()
        if method != "tools/call":
            return await loop.run_in_executor(self.pool, self.execute, ctx, msg)
        tool = str((msg.get("params") or {}).get("name") or "")
        long = tool in LONG_TOOLS
        slots = self._long_slots if long else self._slots
        slot = slots.setdefault(entry.session, asyncio.Semaphore(PER_SESSION_LONG if long else PER_SESSION))
        try:
            await asyncio.wait_for(slot.acquire(), QUEUE_TIMEOUT)
        except asyncio.TimeoutError:
            limit = PER_SESSION_LONG if long else PER_SESSION
            return {"jsonrpc": "2.0", "id": msg_id,
                    "error": {"code": -32000,
                              "message": f"session {entry.session!r} already has {limit} "
                                         f"{'long waits' if long else 'calls'} running; "
                                         f"waited {QUEUE_TIMEOUT:g}s"}}
        cancel = threading.Event()
        key = msg_id if isinstance(msg_id, (str, int)) else None
        if key is not None:
            with self._lock:
                entry.calls[key] = cancel
        try:
            return await loop.run_in_executor(self.long_pool if long else self.pool,
                                              self.execute, ctx, msg, cancel, tool)
        except asyncio.CancelledError:
            # The client dropped the request: tell the tool, as a
            # notifications/cancelled would.
            cancel.set()
            raise
        finally:
            slot.release()
            if key is not None:
                with self._lock:
                    if entry.calls.get(key) is cancel:
                        del entry.calls[key]

    def in_flight(self) -> int:
        with self._lock:
            return (sum(len(e.calls) for e in self._connections.values())
                    + sum(len(m.calls) for m in self._mcp.values()))


def _merged_server():
    from .. import mcp_server

    return mcp_server.SERVER


def session_key() -> str:
    """The key session tokens are derived from: the daemon's API token as it
    is on disk, or ``""`` when there is none yet. Read-only -- building a
    session's environment must not create the token file."""
    from . import paths

    try:
        return paths.token_file().read_text(encoding="utf-8").strip()
    except OSError:
        return ""


#: The session variable naming this daemon's ``/mcp`` URL (set by ``harness``).
URL_ENV = "CLAUNCH_MCP_URL"


def http_url(doc: Optional[Mapping] = None) -> str:
    """This daemon's ``/mcp`` URL: from ``daemon.json`` when it is written,
    else from the configured host and port."""
    from .. import store
    from . import runtime_state

    if doc is None:
        doc = runtime_state.read_daemon_json()
    if not doc or not doc.get("port"):
        try:
            cfg = store.daemon_config()
        except Exception:  # noqa: BLE001 -- an unreadable config: the default port
            cfg = dict(store.DAEMON_DEFAULTS)
        doc = {"host": cfg.get("host"), "port": cfg.get("port")}
    host = str(doc.get("host") or "127.0.0.1")
    host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    return f"http://{host}:{doc.get('port')}{HTTP_PATH}"


def token_for(session: str) -> str:
    """``session``'s MCP token, or ``""`` when the daemon has no key."""
    key = session_key()
    return mcp_forward.session_token(key, session) if key and session else ""


# ---------------------------------------------------------------- routes

APP_KEY = "mcp_endpoint"


def install(app, endpoint: Optional[Endpoint] = None, *,
            session_source: Optional[Callable[[str], Optional[Tuple[Mapping[str, str], str]]]] = None,
            restoring: Optional[Callable[[], bool]] = None,
            on_initialized: Optional[Callable[[str], None]] = None) -> Endpoint:
    """Add the routes and the sweepers to ``app``."""
    from aiohttp import web

    endpoint = endpoint or Endpoint(app["token"], session_source=session_source,
                                    restoring=restoring,
                                    on_initialized=on_initialized)
    app[APP_KEY] = endpoint

    def _error(exc: EndpointError) -> "web.Response":
        # Not ASCII-escaped: Claude Code shows the body of a refused /mcp
        # request to the user as it is.
        return web.json_response({"error": str(exc), "code": exc.code}, status=exc.status,
                                 dumps=lambda o: json.dumps(o, ensure_ascii=False))

    async def _body(request) -> Mapping:
        try:
            body = await request.json()
        except (ValueError, UnicodeError):
            raise EndpointError(400, "bad-request", "body must be JSON")
        return body

    def route(fn, *, is_async=False):
        async def handler(request):
            try:
                body = await _body(request)
                result = await fn(body) if is_async else fn(body)
            except EndpointError as exc:
                return _error(exc)
            return web.json_response(result, dumps=lambda o: json.dumps(o, ensure_ascii=False))
        return handler

    app.router.add_post("/api/mcp/call", route(endpoint.call, is_async=True))
    app.router.add_post("/api/mcp/env", route(endpoint.put_env))
    app.router.add_post("/api/mcp/beat", route(endpoint.beat))
    app.router.add_post("/api/mcp/close", route(endpoint.close))
    app.router.add_post("/api/mcp/cancel", route(endpoint.cancel))

    def _dumps(o):
        return json.dumps(o, ensure_ascii=False)

    async def mcp_post(request):
        try:
            body = await _body(request)
            request["slow_note"] = slow_note(request.headers, body)
            status, answer, extra = await endpoint.http_post(request.headers, body)
        except EndpointError as exc:
            return _error(exc)
        if answer is None:
            return web.Response(status=status, headers=extra)
        return web.json_response(answer, status=status, headers=extra, dumps=_dumps)

    async def mcp_delete(request):
        try:
            session = endpoint.http_session(request.headers)
            endpoint.end_mcp_session(session, str(request.headers.get(MCP_SESSION_HEADER) or ""))
        except EndpointError as exc:
            return _error(exc)
        return web.Response(status=200)

    async def mcp_get(request):
        # No server-initiated stream (see the module docstring).
        return web.Response(status=405, headers={"Allow": "POST, DELETE"})

    app.router.add_post(HTTP_PATH, mcp_post)
    app.router.add_delete(HTTP_PATH, mcp_delete)
    app.router.add_get(HTTP_PATH, mcp_get)

    async def _sweeper(app_):
        async def loop():
            while True:
                await asyncio.sleep(mcp_forward.HEARTBEAT_INTERVAL)
                try:
                    endpoint.sweep()
                except Exception:  # noqa: BLE001 -- the sweeper must survive
                    log.exception("mcp: heartbeat sweep failed")
        async def idle_loop():
            while True:
                await asyncio.sleep(MCP_SWEEP_INTERVAL)
                try:
                    endpoint.sweep_mcp()
                except Exception:  # noqa: BLE001 -- the sweeper must survive
                    log.exception("mcp: idle MCP session sweep failed")
        task = asyncio.ensure_future(loop())
        idle = asyncio.ensure_future(idle_loop())
        yield
        task.cancel()
        idle.cancel()
        endpoint.pool.shutdown(wait=False, cancel_futures=True)
        endpoint.long_pool.shutdown(wait=False, cancel_futures=True)

    app.cleanup_ctx.append(_sweeper)
    return endpoint
