"""The one MCP server Claude Code spawns: ``claunch mcp``.

cflow and mesh shipped as two stdio servers, so a session that wanted both
carried two Python processes and two install steps — and, because the
team-building tools (``spawn``/``children``/``connect``/``disconnect``) rode
along with mesh, installing only cflow silently left an agent with no way to
create a helper at all. There was never a boundary worth that price: the two
sets already reach across it, since ``spawn`` can start a cflow run scoped to
the child it creates.

So they are one server. The tool names are untouched — ``start``/``next``/
``report``/``select``/``status`` from cflow, ``send``/``members``/``history``/
``spawn``/``children``/``connect``/``disconnect`` from mesh — and
:func:`claude_launcher.mcp_rpc.merge` refuses to build the server at all if a
future tool collides, rather than letting one half quietly shadow the other.

The per-feature servers stay importable and stay wired to ``claunch cflow
mcp`` / ``claunch mesh mcp``: installs written before the merge point at those
commands, and an upgrade should not break a session that has not been
reinstalled yet.
"""

from __future__ import annotations


from . import (
    category_mcp, glossary_mcp, knowledge_mcp, observer_mcp, plan_mcp, qa_mcp, sim_mcp, operator_v2_mcp, mcp_rpc, mesh_mcp, reposync_mcp, search_mcp, status_checks_mcp, wait_mcp,
    window_mcp, session_state_mcp, artifact_cleanup_mcp, threads_mcp, prompt_packs_mcp, webdebug_mcp, vm_mcp, session_env,
    cflow_watch_mcp, shell_mcp, timer_mcp, restart_wait_mcp, session_fault_mcp, contexts_mcp, emergency_nudge_mcp, wrapup_mcp,
    execute_mcp, mcp_surface, work_mcp, terminal_mcp,
)
from .cflow import mcp as cflow_mcp
from .cflow2 import mcp as cflow2_mcp
from claude_launcher import request_context


def _operator_session() -> bool:
    """Whether this process serves an operator v2's session.

    The session carries which operator it belongs to (``operators_v2.start``
    writes the variable into its spec, ``session_env.OPERATOR_ENV``), so the
    answer needs no daemon call at a moment the binding may not be written.
    """
    return bool(request_context.getenv(session_env.OPERATOR_ENV))


def _operator_qa() -> bool:
    """Whether that operator keeps session QA on its surface.

    A gds6 operator talks to its user in two places: the Operator view for the
    next action, and the QA pane for a question the user works through over
    several passes (an operator record with ``qa``). The record is the
    authority (``daemon/qa_api.py`` reads it); this variable only carries its
    answer to the surface, which was built before this process could ask.
    """
    return bool(request_context.getenv(session_env.OPERATOR_QA_ENV))


def _hidden_tools() -> tuple:
    """The tool families this process does not offer its session.

    An operator v2's session has no session QA by default: the user it talks
    to is in the Operator view, where its questions are ``opv2_ask``. Hiding
    the tools here keeps that agent from filing a question into a pane nobody
    opens for it; the daemon refuses the same writes as well
    (``daemon/qa_api.py``), which is the enforcement -- this is only the
    surface. An operator whose record keeps QA (``_operator_qa``) is offered
    both. Every other session offers everything.

    ``CLAUNCH_MCP_TOOLS`` (:data:`TOOLS_ENV`) narrows the surface to the tools
    it names, comma-separated: a gds6 job session that runs claude with only
    this server gets flow_status and flow_select and nothing else
    (claunch-cb3kh). A hidden tool is refused when called as well
    (:meth:`mcp_rpc.Server.handle`), so the list is enforced, not drawn.
    """
    hidden = set(qa_mcp.TOOL_NAMES if _operator_session() and not _operator_qa() else ())
    allowed = allowed_tools()
    if allowed is not None:
        hidden |= {t["name"] for srv in SERVERS for t in srv.tools
                   if t.get("name") not in allowed}
    return tuple(sorted(hidden))


#: Comma-separated tool names this process offers; unset or empty offers all.
TOOLS_ENV = "CLAUNCH_MCP_TOOLS"


def allowed_tools() -> "frozenset | None":
    """The names :data:`TOOLS_ENV` allows, or None when it is unset/empty."""
    raw = request_context.getenv(TOOLS_ENV, "")
    names = frozenset(n.strip() for n in raw.split(",") if n.strip())
    return names or None


SERVERS = (
    cflow_mcp.SERVER, mesh_mcp.SERVER, status_checks_mcp.SERVER,
    window_mcp.SERVER, session_state_mcp.SERVER, wait_mcp.SERVER, observer_mcp.SERVER, operator_v2_mcp.SERVER, search_mcp.SERVER,
    glossary_mcp.SERVER,
    knowledge_mcp.SERVER,
    category_mcp.SERVER,
    wrapup_mcp.SERVER,
    sim_mcp.SERVER,
    cflow2_mcp.SERVER,
    cflow_watch_mcp.SERVER,
    reposync_mcp.SERVER,
    artifact_cleanup_mcp.SERVER,
    qa_mcp.SERVER,
    plan_mcp.SERVER,
    threads_mcp.SERVER,
    work_mcp.SERVER,
    shell_mcp.SERVER,
    prompt_packs_mcp.SERVER,
    webdebug_mcp.SERVER,
    vm_mcp.SERVER,
    timer_mcp.SERVER,
    restart_wait_mcp.SERVER,
    session_fault_mcp.SERVER,
    contexts_mcp.SERVER,
    emergency_nudge_mcp.SERVER,
    execute_mcp.SERVER,
    terminal_mcp.SERVER,
)


def _instructions() -> str:
    """The guidance the host shows, without the hidden family's paragraph.

    A tool list that drops qa_* must not keep telling the agent to use them,
    or the operator reads a hint for a door that is not there. Computed for
    each ``initialize`` from the caller's environment
    (``Server.instructions_for``): in the daemon one server answers every
    session (claunch-2tt2r.2). The import-time value stays as
    ``SERVER.instructions`` for readers that want the text without a caller.
    """
    parts = [s.instructions for s in SERVERS if s.instructions]
    if qa_mcp.INSTRUCTIONS in parts and _hidden_tools():
        parts = [p for p in parts if p != qa_mcp.INSTRUCTIONS]
    return "\n\n".join(parts)


def _surface_for() -> str:
    """The MCP surface for this request's caller (legacy or eco).

    ``ENABLE_TOOL_SEARCH`` and ``CLAUNCH_MCP_SURFACE`` come from the caller's
    environment: the process's own in a stdio server, the session's snapshot
    in the daemon's ``/mcp`` endpoint (``request_context``).
    """
    return mcp_surface.resolve_surface(lambda name: request_context.getenv(name))


SERVER = mcp_rpc.merge("claunch", SERVERS, hide=_hidden_tools, instructions=_instructions(),
                       instructions_for=_instructions, surface_for=_surface_for)

#: The merged tool list, for callers that want to report what is offered
#: without speaking JSON-RPC (the installer's summary line, tests).
TOOLS = SERVER.tools


def serve() -> int:
    """Blocking stdio loop; returns when stdin closes."""
    allowed = allowed_tools()
    if allowed is not None:
        unknown = sorted(allowed - {t.get("name") for t in TOOLS})
        if unknown:
            import sys

            print(f"claunch mcp: {TOOLS_ENV} names unknown tool(s): {', '.join(unknown)}",
                  file=sys.stderr)
    from . import mcp_proxy

    return SERVER.serve(proxy=mcp_proxy.Proxy())
