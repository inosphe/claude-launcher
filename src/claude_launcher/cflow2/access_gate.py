"""The start check: a run that writes the tree needs an ``rw`` driver
(claunch-fnu6g C).

:func:`check_start` runs inside :func:`.runtime.start`. A chart whose nodes
need ``ro`` only (:func:`.ir.required_access`) starts as before. One that
needs ``rw`` asks the daemon for the driver's access
(``GET /api/sessions/<name>/access``; inside the daemon, the in-process
:data:`PROVIDER`) and is refused with a :class:`~.runtime.FlowError` when it
is ``ro``. The refusal says the current access and why, what the run needs
and which nodes need it, and how a person changes it -- the agent reads it as
the tool error, and the MCP start puts the same text on the dashboard card
(``cflow2/mcp.py`` ``_start_failed``).

**Whose access.** Never the name a caller claims. In the daemon an MCP call's
session is the envelope's, checked against its session token
(``daemon/mcp_endpoint.py``); a run the daemon starts for a session (the
dashboard) names that session itself. Everywhere else -- the stdio MCP server
and the CLI -- the name is ``CLAUNCH_SESSION`` only when the session token in
the same environment (``CLAUNCH_MCP_TOKEN``, ``mcp_forward.session_token``)
matches it. A session that renames itself in ``CLAUNCH_SESSION`` is judged as
itself or, with no matching token, refused as unidentified. What this does
not stop: a session that reads the daemon's token file can compute another
session's token (``mcp_forward`` module docstring, A5).

**Not enforced yet.** When the daemon cannot answer (not running, or a daemon
from before this change: 404) or has not run its deploy backfill since it
started, nothing is refused -- the start goes on and the payload carries a
warning. A refusal therefore needs this daemon instance's backfill, never a
file an earlier boot left.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional, Tuple

from .. import request_context
from . import ir

#: The daemon sets this at build time (``daemon/api.py``) to answer for a
#: session in-process: ``name -> info | None`` (``daemon.api.session_access``).
PROVIDER: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None

SESSION_ENV = request_context.SESSION_ENV


class AccessRefused(Exception):
    """The refusal text, raised as the runtime's FlowError by the caller."""


def set_provider(fn: Optional[Callable[[str], Optional[Dict[str, Any]]]]) -> None:
    global PROVIDER
    PROVIDER = fn


def identity(driver: str, *, trusted: bool) -> Tuple[str, bool, str]:
    """``(name, verified, how)`` -- whose access the check reads (a session
    the run's slot names, never a name the caller merely claims).

    ``trusted``: the caller is the daemon acting for ``driver`` itself (a
    dashboard start), not a session's own call.
    """
    bound = request_context.bound()
    if request_context.mode() == request_context.DAEMON and request_context.in_call_scope() \
            and bound is not None and bound.session:
        return bound.session, True, "daemon call envelope"
    if trusted and request_context.mode() == request_context.DAEMON:
        return driver, True, "daemon"
    from .. import mcp_forward

    name = (request_context.getenv(SESSION_ENV) or "").strip()
    token = (request_context.getenv(mcp_forward.TOKEN_ENV) or "").strip()
    key = _daemon_key()
    if not name:
        if token:
            # a session's shell with CLAUNCH_SESSION removed still carries its
            # token: the token decides, and it must be the driver's
            if key and mcp_forward.token_matches(key, driver, token):
                return driver, True, "session token"
            return driver, False, (f"{SESSION_ENV} is unset and the session token in this "
                                   f"environment is not {driver!r}'s")
        # a person's terminal (no session environment at all): the slot's
        # driver is the session the run is for, named by the person. A session
        # that removes its token too is not told apart from this (A5).
        return driver, True, "a person's terminal"
    if key and token and mcp_forward.token_matches(key, name, token):
        return name, True, "session token"
    return name, False, "session token missing or not this session's"


def _daemon_key() -> str:
    from ..daemon import paths

    try:
        return paths.token_file().read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def lookup(name: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """``(info, why)``: the daemon's answer for ``name``, or None and why not."""
    if PROVIDER is not None and request_context.mode() == request_context.DAEMON:
        try:
            return PROVIDER(name), "in-process"
        except Exception as exc:  # noqa: BLE001 -- unknown is not ro
            return None, f"in-process lookup failed: {exc}"
    try:
        from .. import daemon_client
        from ..daemon import runtime_state

        doc = runtime_state.read_daemon_json()
        if not doc:
            return None, "no daemon is running"
        token = _daemon_key()
        client = daemon_client.DaemonClient(daemon_client._base_url(doc), token)
        from urllib.parse import quote

        return client.request("GET", f"/api/sessions/{quote(name, safe='')}/access",
                              timeout=5.0), "daemon"
    except Exception as exc:  # noqa: BLE001 -- unknown is not ro
        status = getattr(exc, "status", None)
        if status == 404:
            return None, "the daemon does not know this session or predates the check"
        return None, f"the daemon did not answer ({exc})"


def refusal(name: str, info: Dict[str, Any], need: Dict[str, Any], workflow: str) -> str:
    nodes = ", ".join(
        f"{b['label']} ({', '.join(b['effects']) or 'requires: rw'})" for b in need["by"][:4])
    more = len(need["by"]) - 4
    if more > 0:
        nodes += f", +{more} more"
    why_need = (f"the workflow declares requires: {need['declared']}" if need.get("declared")
                else f"nodes that write the working tree: {nodes}")
    return (f"refused: {workflow} needs a read-write (rw) session and {name} is read-only "
            f"(ro: {info.get('reason') or info.get('source') or 'default'}). "
            f"Needed because of {why_need}. "
            f"To run it, {info.get('change') or 'a person sets the session to rw in the dashboard'}.")


def check_start(chart: ir.Chart, *, driver: str, caller: str,
                trusted: bool = False) -> Optional[str]:
    """Raise :class:`AccessRefused` when the run needs ``rw`` and the driver
    is ``ro``; answer a warning string when the check could not be made
    (nothing enforced yet), None when it passed or did not apply."""
    need = ir.required_access(chart)
    if need["access"] != ir.ACCESS_RW:
        return None
    name, verified, how = identity(str(driver or ""), trusted=trusted)
    if not name:
        return None  # a person's own start, no session in it
    info, why = lookup(name)
    if not info:
        return f"access check skipped for {name}: {why}"
    if not info.get("enforced"):
        return (f"access check not enforced yet (the daemon has not run its tree backfill "
                f"since it started): {name} is {info.get('access')}")
    if not verified:
        raise AccessRefused(
            f"refused: {chart.name} needs a read-write (rw) session and the caller's session "
            f"could not be identified ({how}); a session's access is read for the session the "
            f"daemon gave this environment, not for a name in {SESSION_ENV}")
    if info.get("access") == ir.ACCESS_RW:
        return None
    raise AccessRefused(refusal(name, info, need, chart.name))
