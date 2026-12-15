"""The JSON-RPC 2.0 stdio plumbing every claunch MCP server shares.

A newline-delimited subset of MCP — initialize / tools/list / tools/call /
ping — with no SDK dependency. cflow and mesh each grew their own copy of this
loop, identical down to the error envelope; the copies are now one, so a fix to
the wire format cannot land in one server and miss the other.

A :class:`Server` is *what* is exposed (a name, a tool list, a dispatch
function, the exceptions that mean "the agent asked for something impossible"
rather than "the server broke"). :func:`merge` composes several into one, which
is how a single ``claunch mcp`` process serves both feature sets.

:meth:`Server.serve` runs each ``tools/call`` on a worker thread. The host
sends calls concurrently and moves one that passes 120 s into the background,
so a loop that answered one line at a time made a ``wait 600`` hold every later
call of the session behind it (claunch-368ef). A ``notifications/cancelled``
sets the call's :func:`cancel_event`; a call that has not started is dropped.

Every tool call that ends in an exception is written to the session's
``mcp-server.log`` (:func:`record`, claunch-f7osr): a refusal (one of
``errors``) as one line, and a crash (anything else) with its traceback just
before the process exits. The host keeps none of this -- its MCP log says
only ``Connection closed`` -- and the traceback on stderr went nowhere.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple
from claude_launcher import request_context

PROTOCOL_VERSION = "2024-11-05"

#: Worker threads for ``tools/call``. A call past this many in flight waits
#: for a free worker.
MAX_CALL_WORKERS = 32

#: The per-session log of failed tool calls, next to the session's
#: ``output.log`` (``daemon/sessions/<session>/``).
LOG_NAME = "mcp-server.log"
#: When a write would take the log past this size, the log is moved to
#: ``<name>.1`` (replacing the previous one) and a new one is started, so a
#: session holds at most about twice this much.
LOG_MAX_BYTES = 1 << 20
#: The arguments are logged as their JSON text cut to this many characters:
#: enough to tell which call it was, not a copy of a message body.
LOG_ARGS_CHARS = 400
#: A traceback longer than this keeps its last part (where the raise is).
LOG_TRACEBACK_CHARS = 32_000

_current = threading.local()
_log_lock = threading.Lock()


def log_path() -> Optional[Path]:
    """Where this process records failed tool calls, or ``None``.

    ``None`` when the process serves no claunch session (``CLAUNCH_SESSION``
    unset, e.g. an ``mcp`` started by hand). There is no fallback location:
    a fixed name under ``/tmp`` is shared by every session on the machine
    (AGENTS.md).
    """
    session = request_context.getenv("CLAUNCH_SESSION", "").strip()
    if not session:
        return None
    from .daemon import paths

    return paths.session_dir(session) / LOG_NAME


def _cut(text: str, limit: int, *, keep_tail: bool = False) -> str:
    if len(text) <= limit:
        return text
    dropped = len(text) - limit
    if keep_tail:
        return f"...({dropped} chars cut)\n" + text[-limit:]
    return text[:limit] + f"...({dropped} chars cut)"


def record(kind: str, *, server: str, method: object, tool: Optional[str] = None,
           args: object = None, message: str = "",
           trace: Optional[str] = None,
           diagnostic: Optional[str] = None) -> Optional[Path]:
    """Append one failed call to :func:`log_path`; return the file written.

    ``kind`` is ``refused`` (an exception in the server's ``errors``: the
    agent got an error result) or ``crash`` (anything else: the process is
    about to exit). ``diagnostic`` is evidence a refusal carries for the log
    only (the exception's ``diagnostic`` attribute, e.g. the thread stacks of a
    git timeout, claunch-jtiaw); the agent's error text never includes it. This never raises -- it runs on the way to ``os._exit``,
    and a logging problem must not change how the call ends -- and returns
    ``None`` when nothing was written.
    """
    try:
        path = log_path()
        if path is None:
            return None
        entry = {
            "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "session": request_context.getenv("CLAUNCH_SESSION", ""),
            "pid": os.getpid(),
            "server": server,
            "kind": kind,
            "method": method,
            "tool": tool,
            "args": _cut(json.dumps(args, ensure_ascii=False, default=str), LOG_ARGS_CHARS),
            "message": message,
        }
        if trace:
            entry["traceback"] = _cut(trace, LOG_TRACEBACK_CHARS, keep_tail=True)
        if diagnostic:
            entry["diagnostic"] = _cut(diagnostic, LOG_TRACEBACK_CHARS)
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with _log_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            if size and size + len(line.encode("utf-8")) > LOG_MAX_BYTES:
                os.replace(path, path.with_name(path.name + ".1"))
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line)
        return path
    except Exception:
        return None


def _call_gist(msg: object) -> Tuple[object, Optional[str], object]:
    """``(method, tool name, arguments)`` of a request, for :func:`record`."""
    if not isinstance(msg, dict):
        return None, None, None
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    tool = params.get("name") if msg.get("method") == "tools/call" else None
    return msg.get("method"), (str(tool) if tool is not None else None), params.get("arguments")


def _record_crash(server: str, msg: object) -> None:
    """Log the exception being handled as a crash, and say where on stderr."""
    exc = sys.exc_info()[1]
    method, tool, args = _call_gist(msg)
    path = record("crash", server=server, method=method, tool=tool, args=args,
                  message=f"{type(exc).__name__}: {exc}", trace=traceback.format_exc())
    if path is not None:
        print(f"claunch mcp: crash recorded in {path}", file=sys.stderr)


def _progress_sender(msg: dict, write: Callable[[dict], None]):
    """What :func:`progress` calls for this request, or None when the host
    sent no ``_meta.progressToken`` with it (it did not ask for progress)."""
    meta = (msg.get("params") or {}).get("_meta")
    token = meta.get("progressToken") if isinstance(meta, dict) else None
    if isinstance(token, bool) or not isinstance(token, (str, int)):
        return None

    def send(done: float, total: Optional[float], message: str) -> None:
        params: dict = {"progressToken": token, "progress": done}
        if total is not None:
            params["total"] = total
        if message:
            params["message"] = message
        write({"jsonrpc": "2.0", "method": "notifications/progress", "params": params})

    return send


def cancel_event() -> threading.Event:
    """The event set when the host cancels the call this thread is running.

    Outside :meth:`Server.serve` (a direct :meth:`Server.handle`, a test) there
    is no host to cancel, and the event returned is never set.
    """
    event = getattr(_current, "cancel", None)
    return event if event is not None else threading.Event()


def progress(done: float, total: Optional[float] = None, message: str = "") -> bool:
    """Send ``notifications/progress`` for the call this thread is running.

    A host that cuts a call off after a stretch with no response and no
    progress (Claude Code: ``CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT``, 1800 s for a
    stdio server) restarts that stretch on each of these, so a tool that waits
    longer than the limit sends one now and then (claunch-2ybw3.4). Nothing is
    sent, and False is returned, when the host gave the call no
    ``progressToken``, when the call was cancelled, or outside
    :meth:`Server.serve` (a direct :meth:`Server.handle`, a test).
    """
    send = getattr(_current, "progress", None)
    if send is None or cancel_event().is_set():
        return False
    send(done, total, message)
    return True


class ToolNameCollision(Exception):
    """Two merged servers offer the same tool name.

    Raised at import time rather than left to whichever server the dispatch
    map happened to see last: a silently shadowed tool is a feature that
    stops working with no error anywhere.
    """


@dataclass(frozen=True)
class Server:
    """One MCP surface: its identity, its tools, and how to run them.

    ``errors`` are the exception types that become a tool result with
    ``isError: true`` — a message written for the agent to read and act on.
    Anything else propagates and kills the process, which is the right
    outcome for a bug: a server quietly answering "error" to every call is
    harder to diagnose than one that is visibly gone.
    """

    name: str
    tools: Tuple[dict, ...]
    dispatch: Callable[[str, dict], dict]
    errors: Tuple[type, ...]
    #: The guidance text ``initialize`` hands the host.
    instructions: str = ""
    #: Tool names this process leaves out of ``tools/list`` and refuses in
    #: ``tools/call``, read on every request rather than fixed at import: one
    #: shipped server serves every session, and a session whose surface
    #: differs (an operator v2 has no session QA) hides that family for
    #: itself by what its environment says it is.
    hide: Optional[Callable[[], Sequence[str]]] = None
    #: When set, ``initialize`` answers this instead of :attr:`instructions`,
    #: computed for the request: in the daemon one server answers every
    #: session, so guidance that depends on the session (a hidden family's
    #: paragraph) cannot be fixed at import (claunch-2tt2r.2).
    instructions_for: Optional[Callable[[], str]] = None
    #: Which surface the request's caller gets: ``legacy`` (the tools in
    #: :attr:`tools`) or ``eco`` (the two-tool dispatcher + help surface
    #: derived from them, ``mcp_surface``). Read per request like :attr:`hide`,
    #: because one daemon serves sessions with different environments.
    surface_for: Optional[Callable[[], str]] = None
    #: ``(tool name, family name)`` for every tool, filled by :func:`merge`: the
    #: eco catalog groups tools by the feature server that owns them.
    owners: Tuple[Tuple[str, str], ...] = ()

    def current_instructions(self) -> str:
        """The guidance for this request's caller."""
        return self.instructions_for() if self.instructions_for is not None else self.instructions

    def hidden(self) -> frozenset:
        """The tool names hidden from this process right now."""
        return frozenset(self.hide() or ()) if self.hide is not None else frozenset()

    def current_surface(self) -> str:
        """``legacy`` or ``eco`` for this request's caller."""
        from . import mcp_surface

        raw = self.surface_for() if self.surface_for is not None else mcp_surface.LEGACY
        return raw if raw in mcp_surface._SURFACES else mcp_surface.LEGACY

    def visible_tools(self) -> List[dict]:
        """The legacy tool list for this caller, hidden families removed."""
        hidden = self.hidden()
        return list(self.tools) if not hidden else [t for t in self.tools if t.get("name") not in hidden]

    def tools_for(self, surface: Optional[str] = None) -> List[dict]:
        """The tools ``tools/list`` publishes on ``surface`` for this caller."""
        from . import mcp_surface

        visible = self.visible_tools()
        if (surface or self.current_surface()) == mcp_surface.ECO:
            return mcp_surface.eco_tools(visible, self.owners)
        return visible

    def _eco_call(self, msg_id, name: str, args: dict):
        """Answer one ``tools/call`` on the eco surface."""
        from . import mcp_surface

        try:
            if name == mcp_surface.HELP_TOOL:
                payload = mcp_surface.help_payload(args, self.visible_tools(), self.owners)
            elif name == mcp_surface.CALL_TOOL:
                tool = args.get("tool")
                if not isinstance(tool, str) or not tool.strip():
                    raise self.errors[0](
                        "call requires 'tool' (a tool name from help)"
                    )
                tool = tool.strip()
                if tool in (mcp_surface.HELP_TOOL, mcp_surface.CALL_TOOL):
                    raise self.errors[0](
                        f"tool {tool!r} is the eco surface itself; call it directly"
                    )
                visible = {t.get("name") for t in self.visible_tools()}
                if tool in self.hidden() or tool not in visible:
                    raise self.errors[0](f"tool {tool!r} is not available to this session")
                inner = args.get("arguments")
                if inner is None:
                    inner = {}
                if not isinstance(inner, dict):
                    raise self.errors[0]("call.arguments must be an object")
                payload = self.dispatch(tool, inner)
            else:
                raise self.errors[0](
                    f"unknown tool {name!r} on the eco surface; use help for the "
                    "catalog and call to run a tool"
                )
        except self.errors as exc:
            record("refused", server=self.name, method="tools/call", tool=name,
                   args=args, message=str(exc),
                   diagnostic=getattr(exc, "diagnostic", None))
            return _result(
                msg_id,
                {"content": [{"type": "text", "text": f"error: {exc}"}], "isError": True},
            )
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        return _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": False})

    def handle(self, msg: dict) -> Optional[dict]:
        """Return a response dict, or ``None`` for notifications."""
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            from . import __version__

            return _result(
                msg_id,
                {
                    "protocolVersion": params.get("protocolVersion")
                    or PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": self.name, "version": __version__},
                    **({"instructions": text} if (text := self.current_instructions()) else {}),
                },
            )
        if method == "notifications/initialized":
            # The host finished its handshake: tell the daemon, so a session's
            # opening can wait for its servers (claunch-xixag).
            from .daemon import mcp_ready

            mcp_ready.announce()
            return None
        if method == "notifications/cancelled":
            return None
        if method == "ping":
            return _result(msg_id, {})
        if method == "tools/list":
            return _result(msg_id, {"tools": self.tools_for()})
        if method == "tools/call":
            name = str(params.get("name") or "")
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                args = {}
            from . import mcp_surface

            if self.current_surface() == mcp_surface.ECO:
                return self._eco_call(msg_id, name, args)
            try:
                if name in self.hidden():
                    raise self.errors[0](f"tool {name!r} is not available to this session")
                payload = self.dispatch(name, args)
                text = json.dumps(payload, ensure_ascii=False, indent=2)
                return _result(
                    msg_id,
                    {"content": [{"type": "text", "text": text}], "isError": False},
                )
            except self.errors as exc:
                record("refused", server=self.name, method=method, tool=name,
                       args=args, message=str(exc),
                       diagnostic=getattr(exc, "diagnostic", None))
                return _result(
                    msg_id,
                    {
                        "content": [{"type": "text", "text": f"error: {exc}"}],
                        "isError": True,
                    },
                )
        if msg_id is None:
            return None  # unknown notification: ignore
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"method not found: {method}"},
        }

    def serve(self, proxy=None) -> int:
        """Blocking stdio loop; returns when stdin closes.

        ``tools/call`` runs on a worker thread and answers when it finishes, in
        any order (the host matches responses by id). Everything else is
        answered inline, in order.

        ``proxy`` (``mcp_proxy.Proxy``) is asked first for each call: a
        response from it is the daemon's (claunch-2tt2r.1), and None means
        the call runs here. Cancellations and the end of stdin are passed on
        to it.
        """
        stdin = detach_stdin()
        stdout = sys.stdout.buffer
        write_lock = threading.Lock()
        pending: Dict[object, threading.Event] = {}
        pending_lock = threading.Lock()

        def write(response: dict) -> None:
            data = json.dumps(response, ensure_ascii=False).encode("utf-8") + b"\n"
            with write_lock:
                stdout.write(data)
                stdout.flush()

        def run_call(msg: dict, cancel: threading.Event) -> None:
            msg_id = msg.get("id")
            try:
                if cancel.is_set():
                    return
                _current.cancel = cancel
                _current.progress = _progress_sender(msg, write)
                response = proxy.forward(msg) if proxy is not None else None
                if response is None:
                    response = self.handle(msg)
            except BaseException:
                # An exception outside ``errors`` is a bug and kills the
                # process, as it did when calls ran on the main thread. The
                # log is written first: stderr is not kept by the host.
                _record_crash(self.name, msg)
                traceback.print_exc()
                sys.stderr.flush()
                os._exit(1)
            finally:
                _current.cancel = None
                _current.progress = None
                with pending_lock:
                    if pending.get(msg_id) is cancel:
                        del pending[msg_id]
            # The host has dropped a cancelled request; a late answer to it
            # is not sent.
            if response is not None and not cancel.is_set():
                write(response)

        with ThreadPoolExecutor(max_workers=MAX_CALL_WORKERS,
                                thread_name_prefix="mcp-call") as pool:
            for raw in iter(stdin.readline, b""):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    msg = json.loads(raw.decode("utf-8"))
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                method = msg.get("method")
                msg_id = msg.get("id")
                if method == "tools/call" and isinstance(msg_id, (str, int)):
                    cancel = threading.Event()
                    with pending_lock:
                        pending[msg_id] = cancel
                    pool.submit(run_call, msg, cancel)
                    continue
                if method == "notifications/cancelled":
                    request_id = (msg.get("params") or {}).get("requestId")
                    with pending_lock:
                        cancel = pending.get(request_id) if isinstance(request_id, (str, int)) else None
                    if cancel is not None:
                        cancel.set()
                        if proxy is not None:
                            proxy.cancel(request_id)
                    continue
                try:
                    response = self.handle(msg)
                except BaseException:
                    # Answered inline (initialize, notifications/initialized,
                    # ping): the exception ends serve and the process.
                    _record_crash(self.name, msg)
                    raise
                if response is not None:
                    write(response)
            # stdin closed: the host is gone, so nothing in flight is wanted.
            with pending_lock:
                for cancel in pending.values():
                    cancel.set()
        if proxy is not None:
            proxy.close()
        return 0


def detach_stdin():
    """The binary reader for the host's requests, with fd 0 moved off the pipe.

    Every subprocess this process starts without ``stdin=`` inherits fd 0. On
    Windows, a child that inherits the request pipe while :meth:`Server.serve`
    has a read pending on it does not exit: ``git rev-parse`` with
    ``capture_output=True`` ran into its timeout every time (claunch-jtiaw,
    cause unknown). The call sites are many (claunch-jtiaw.1 lists them), so
    instead of passing ``stdin=DEVNULL`` at each, the pipe is duplicated to a
    new descriptor that only this reader uses, and fd 0 is pointed at the null
    device. Children then inherit the null device whatever they pass.

    Only a ``sys.stdin`` that really is fd 0 is moved. Anything else (a test's
    stand-in, a closed or missing stdin) is read as before, and so is fd 0
    itself when any step of the move fails.
    """
    stream = sys.stdin
    fallback = getattr(stream, "buffer", stream)
    try:
        if stream is None or stream.fileno() != 0:
            return fallback
    except (AttributeError, ValueError, OSError):
        return fallback
    try:
        keep = os.dup(0)
    except OSError:
        return fallback
    try:
        nul = os.open(os.devnull, os.O_RDONLY)
        try:
            os.dup2(nul, 0)
        finally:
            os.close(nul)
    except OSError:
        os.close(keep)
        return fallback
    return os.fdopen(keep, "rb")


def merge(name: str, servers: Sequence[Server],
          hide: Optional[Callable[[], Sequence[str]]] = None,
          instructions: Optional[str] = None,
          instructions_for: Optional[Callable[[], str]] = None,
          surface_for: Optional[Callable[[], str]] = None) -> Server:
    """One server offering every tool of ``servers``, dispatched by name.

    Tool names stay as they are — no prefixing. The agent-facing names are
    written into the skills and into every error message the servers produce,
    and a merge that renamed them would make the docs lie for the sake of a
    namespace nothing is currently competing for. :class:`ToolNameCollision`
    is what keeps that assumption honest as tools are added.

    ``hide`` is the merged surface's own :attr:`Server.hide`: a process that
    serves one session with a narrower surface decides it there, since the
    per-feature servers below it are shared by every session. ``instructions``
    likewise overrides the joined guidance, for the same reason.
    ``surface_for`` chooses per request between the legacy tool list and the
    compact eco surface (``mcp_surface``); the family map the eco catalog
    needs is collected here from the servers that own each tool.
    """
    owner: Dict[str, Server] = {}
    tools: List[dict] = []
    for server in servers:
        for tool in server.tools:
            tool_name = str(tool.get("name") or "")
            if tool_name in owner:
                raise ToolNameCollision(
                    f"tool {tool_name!r} is offered by both "
                    f"{owner[tool_name].name!r} and {server.name!r} — rename one "
                    f"before merging them into {name!r}"
                )
            owner[tool_name] = server
            tools.append(tool)

    def dispatch(tool_name: str, args: dict) -> dict:
        server = owner.get(tool_name)
        if server is None:
            # Raised as the *first* server's error type so the envelope stays
            # an agent-readable tool error rather than a crash.
            raise servers[0].errors[0](f"unknown tool {tool_name!r}")
        return server.dispatch(tool_name, args)

    errors: Tuple[type, ...] = tuple(
        dict.fromkeys(err for server in servers for err in server.errors)
    )
    return Server(
        name=name, tools=tuple(tools), dispatch=dispatch, errors=errors,
        instructions=(instructions if instructions is not None
                      else "\n\n".join(s.instructions for s in servers if s.instructions)),
        hide=hide, instructions_for=instructions_for,
        surface_for=surface_for,
        owners=tuple((str(t.get("name") or ""), server.name)
                     for server in servers for t in server.tools),
    )


def _result(msg_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}
