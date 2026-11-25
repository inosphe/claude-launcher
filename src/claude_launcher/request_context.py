"""Who an MCP tool call acts for: the one place that answers session, env and cwd.

Until now the claunch MCP server ran as one stdio process per session, so a
tool read its caller from the process: ``os.environ["CLAUNCH_SESSION"]``, the
rest of the session's environment, and ``os.getcwd()``. claunch-2tt2r moves
tool execution into the daemon, where one process serves every session and
none of those belong to the caller (claunch-397do's audit counted 47 identity
reads, 5 whole-environment subprocess hand-offs and 23 cwd reads on the tool
path). Every such read now asks this module instead, and this module answers
from one of two sources depending on the process's :func:`mode`:

``"process"`` (the default -- the stdio server, the CLI, tests)
    The process is one session. :func:`current` reads ``os.environ`` and
    ``os.getcwd()`` **on every call**, never caching, so a value changed after
    import (a test's monkeypatch, a CLI that sets a variable for itself) is
    seen exactly as a direct read would see it. Nothing changes for these
    callers.

``"daemon"`` (set by the daemon's entry point, ``daemon/__main__.py``)
    The process serves many sessions. :func:`current` answers the context a
    request bound with :func:`bind`. On a thread that serves MCP calls
    (:func:`call_scope`, entered by ``daemon/mcp_endpoint.py`` around every
    call) an unbound read raises :class:`NoRequestContext`. It never falls
    back to the process there: a silent fallback is exactly how a tool ended
    up acting for ``DEFAULT_SCOPE`` or ``terminal`` (``cflow/state.py``
    current_scope, ``cflow2/store.py`` normalize_scope,
    ``reposync_flow.actor``). The daemon's own work -- clocks, sweeps, API
    handlers, none of them inside a call scope -- reads the daemon's process
    as it did before daemon mode existed: the daemon acting for itself is
    the right answer for them, and requiring a bind at every one of the
    daemon's thread entry points would turn one missed entry point into a
    daemon function that stops after the next restart (claunch-2tt2r.1,
    plan decision d-scope).

The context is a :mod:`contextvars` value, so it follows ``asyncio`` tasks and
``asyncio.to_thread``. ``ThreadPoolExecutor.submit`` and
``loop.run_in_executor`` do not copy it -- a worker must enter it itself
(:func:`bind` inside the worker, or ``contextvars.copy_context().run``).

:data:`PROCESS_CONNECTION_ID` is drawn once per process. State that lives for
one MCP conversation (the run fence in ``cflow/mcp.py``, the reply-delta cache)
keys on :func:`connection_key` -- ``(session, connection_id)`` -- so in process
mode the key is constant for the process's life, which is today's meaning
("one process = one conversation"), and in daemon mode two connections of the
same session (a subagent, ``/mcp`` reconnect, resume) do not clear each other.

``tools/check_mcp_env.py`` refuses a direct ``os.environ``/``os.getcwd`` read in
the modules a tool call reaches; this module is the one exemption.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import threading
import uuid
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Dict, Iterator, Mapping, Optional, Tuple

SESSION_ENV = "CLAUNCH_SESSION"

PROCESS = "process"
DAEMON = "daemon"
_MODES = (PROCESS, DAEMON)

#: This process's connection id in process mode: one per process, drawn at
#: import. A stdio server process is one MCP conversation.
PROCESS_CONNECTION_ID = "proc-" + uuid.uuid4().hex[:16]

_mode = PROCESS


class NoRequestContext(RuntimeError):
    """A daemon-mode read with no request context bound.

    Raised instead of answering the daemon's own environment, which would make
    the call act for no session (or for the session the daemon was started
    from) without saying so.
    """


@dataclass(frozen=True)
class RequestContext:
    """The caller of one tool call.

    ``env`` is the caller's environment as the caller sees it (in the daemon:
    the snapshot its proxy sent); ``session`` is its ``CLAUNCH_SESSION`` kept
    apart so a context can name a session whose env omits it.
    """

    session: str
    cwd: str
    env: Mapping[str, str] = field(default_factory=dict)
    connection_id: str = ""

    def getenv(self, name: str, default: Optional[str] = None) -> Optional[str]:
        """The env's value as written (a process-mode read is byte-for-byte
        ``os.environ.get``); ``session`` stands in for ``CLAUNCH_SESSION`` only
        when the env lacks it."""
        value = self.env.get(name)
        if value is None and name == SESSION_ENV and self.session:
            return self.session
        return default if value is None else value


_current: contextvars.ContextVar[Optional[RequestContext]] = contextvars.ContextVar(
    "claunch_request_context", default=None
)


def mode() -> str:
    return _mode


def set_mode(value: str) -> None:
    """Set this process's mode once, at its entry point."""
    global _mode
    if value not in _MODES:
        raise ValueError(f"request_context mode must be one of {_MODES}, not {value!r}")
    _mode = value


def _process_context() -> RequestContext:
    return RequestContext(
        session=(os.environ.get(SESSION_ENV) or "").strip(),
        cwd=os.getcwd(),
        env=os.environ,
        connection_id=PROCESS_CONNECTION_ID,
    )


_call_thread = threading.local()


@contextlib.contextmanager
def call_scope() -> Iterator[None]:
    """Mark this thread as running one MCP call for the block.

    In daemon mode an unbound read inside the block raises; outside every
    call scope it reads the daemon's own process (see the module docstring).
    The mark is per thread: work a call hands to another thread carries its
    context only through ``contextvars.copy_context().run``.
    """
    depth = getattr(_call_thread, "depth", 0)
    _call_thread.depth = depth + 1
    try:
        yield
    finally:
        _call_thread.depth = depth


def in_call_scope() -> bool:
    """Whether this thread is inside :func:`call_scope`."""
    return getattr(_call_thread, "depth", 0) > 0


def current() -> RequestContext:
    """The bound context; unbound, the process -- except inside a daemon call scope."""
    ctx = _current.get()
    if ctx is not None:
        return ctx
    if _mode == PROCESS or not in_call_scope():
        return _process_context()
    raise NoRequestContext(
        "no request context bound in a daemon MCP call: a tool call must enter its "
        "caller's context (request_context.bind) before reading session, env or cwd"
    )


def bound() -> Optional[RequestContext]:
    """The explicitly bound context, without the process fallback."""
    return _current.get()


@contextlib.contextmanager
def bind(ctx: RequestContext) -> Iterator[RequestContext]:
    """Run the block as *ctx*'s call."""
    token = _current.set(ctx)
    try:
        yield ctx
    finally:
        _current.reset(token)


def session() -> str:
    """The caller's session name, stripped; ``""`` when it has none."""
    return (current().getenv(SESSION_ENV) or "").strip()


def getenv(name: str, default: Optional[str] = None) -> Optional[str]:
    """One variable of the caller's environment."""
    return current().getenv(name, default)


def environ_view() -> Mapping[str, str]:
    """The caller's environment, read-only.

    In process mode the view is over ``os.environ`` itself, so it shows a
    change made after the call (a test's monkeypatch) but refuses writes:
    ``environ_view()["X"] = ...`` raises ``TypeError`` instead of changing the
    process's environment (claunch-2tt2r.1).
    """
    ctx = current()
    if ctx.env is os.environ:
        return MappingProxyType(os.environ)
    return MappingProxyType(dict(ctx.env, **({SESSION_ENV: ctx.session} if ctx.session else {})))


def environ() -> Dict[str, str]:
    """A copy of the caller's environment, for a subprocess's ``env=``."""
    return dict(environ_view())


def cwd() -> str:
    """The caller's working directory."""
    return current().cwd


def connection_key() -> Tuple[str, str]:
    """``(session, connection_id)``: the key of state that lives for one MCP conversation."""
    ctx = current()
    return ((ctx.getenv(SESSION_ENV) or "").strip(), ctx.connection_id)
