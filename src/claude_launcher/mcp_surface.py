"""The claunch MCP tool surface: legacy (one tool each) or eco (dispatcher + help).

One MCP server answers every session (``mcp_server.SERVER``), and two
different clients reach it differently:

``legacy``
    The 191 tools as they were always published. A client whose
    ``ENABLE_TOOL_SEARCH`` is on (the default, ``true``, or ``auto``) can
    defer those definitions and search for the ones it needs.

``eco``
    Two tools — :data:`HELP_TOOL` and :data:`CALL_TOOL` — derived at request
    time from the same tool metadata the legacy list is built from. A session
    with ``ENABLE_TOOL_SEARCH=false`` inlines every tool definition into its
    prompt; the compact surface makes that cheap. The catalog is read on
    demand through ``help`` and a tool runs through ``call``.

The mode is chosen from the caller's own environment (``request_context``):
an explicit ``CLAUNCH_MCP_SURFACE=legacy|eco`` always wins, independently of
``ENABLE_TOOL_SEARCH``. When that variable is unset, ``ENABLE_TOOL_SEARCH``
false (``0``/``false``/``no``/``off``) selects eco and every other value,
including unset and ``auto``, keeps legacy. This module also owns the
per-session setting helpers used by the session form and the restart routes
(:func:`with_tool_search`, :func:`parse_tool_search`, :func:`with_surface`,
:func:`parse_surface`, :func:`parse_mcp_settings`) and the metrics the detail
panel shows (:func:`metrics`).
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

#: The Claude Code switch that decides whether MCP tool definitions are loaded
#: lazily through tool search or inlined in the request.
TOOL_SEARCH_ENV = "ENABLE_TOOL_SEARCH"

#: Explicit claunch-side surface choice: ``legacy`` or ``eco``. When set it
#: wins over the default rule derived from ``ENABLE_TOOL_SEARCH`` in both
#: directions. Unset keeps the rule: false selects eco, everything else legacy.
SURFACE_ENV = "CLAUNCH_MCP_SURFACE"

LEGACY = "legacy"
ECO = "eco"
_SURFACES = (LEGACY, ECO)

#: Values of ENABLE_TOOL_SEARCH that turn tool search off.
_DISABLED = frozenset({"0", "false", "no", "off"})
_AUTO_N = re.compile(r"^auto:\d+$")

#: Tool names offered by the eco surface. Neither collides with a legacy tool
#: (``tests/test_mcp_surface.py`` pins that against the merged server).
HELP_TOOL = "help"
CALL_TOOL = "call"


def call_tool_name(msg: Mapping) -> str:
    """The tool a ``tools/call`` message names, unwrapping the eco dispatcher.

    On the eco surface ``params.name`` is always :data:`CALL_TOOL` and the
    real tool name is in ``params.arguments.tool``. Callers that classify or
    forward by tool name (long waits, slow-request notes, the stdio proxy's
    forward list, the daemon's envelope check) read the real name here.
    """
    if not isinstance(msg, Mapping):
        return ""
    params = msg.get("params")
    if not isinstance(params, Mapping):
        return ""
    name = str(params.get("name") or "")
    if name != CALL_TOOL:
        return name
    args = params.get("arguments")
    if isinstance(args, Mapping):
        inner = args.get("tool")
        if isinstance(inner, str) and inner.strip():
            return inner.strip()
    return name

_HELP_TOOL = {
    "name": HELP_TOOL,
    "description": (
        "List claunch tools and their usage. Call with no arguments for the "
        "families and tool names; with {\"family\": \"<name>\"} for that "
        "family's tools; with {\"tool\": \"<name>\"} for one tool's full "
        "description and input schema. Use this before calling an unfamiliar "
        "tool through call."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "family": {"type": "string", "description": "a family name from the no-argument list"},
            "tool": {"type": "string", "description": "one tool name from the catalog"},
        },
    },
}

_CALL_TOOL = {
    "name": CALL_TOOL,
    "description": (
        "Run one claunch tool through the compact dispatcher. Give "
        "{\"tool\": \"<name from help>\", \"arguments\": {...}} using that "
        "tool's input schema from help."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "tool": {"type": "string", "description": "the tool name from help"},
            "arguments": {
                "type": "object",
                "description": "the tool's own arguments object (from help)",
            },
        },
        "required": ["tool"],
    },
}


# --------------------------------------------------------------------------- #
# ENABLE_TOOL_SEARCH setting
# --------------------------------------------------------------------------- #
def tool_search_disabled(env: Optional[Mapping[str, str]]) -> bool:
    """Whether ``env`` sets Claude Code's tool search off (inlining tools)."""
    value = str((env or {}).get(TOOL_SEARCH_ENV) or "").strip().lower()
    return value in _DISABLED


def normalize_tool_search(value) -> Optional[str]:
    """``value`` as the canonical ENABLE_TOOL_SEARCH setting, or ``None``.

    ``None`` (or an empty string) means "no session override — inherit the
    profile's env". Booleans are accepted because the setting is a two-way
    switch to most callers. Claude Code's spellings ``true``, ``false``,
    ``auto`` and ``auto:<n>`` are kept as written (lower-cased); anything
    else raises :class:`ValueError`.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value).strip().lower()
    if not text:
        return None
    if text in ("true", "false", "auto") or _AUTO_N.match(text):
        return text
    raise ValueError(
        "ENABLE_TOOL_SEARCH must be true, false, auto, auto:<n>, or null "
        "(inherit the profile's env)"
    )


def parse_tool_search(body) -> Optional[str]:
    """The ``{"value": ...}`` body of the session restart route."""
    if not isinstance(body, Mapping) or "value" not in body:
        raise ValueError(
            "tool_search is {'value': 'true'|'false'|'auto'|null}"
        )
    return normalize_tool_search(body.get("value"))


def with_tool_search(
    env: Optional[Mapping[str, str]], *, value
) -> Dict[str, str]:
    """``env`` with the session's ENABLE_TOOL_SEARCH answer written into it.

    ``value=None`` removes the session's own key so the profile's env applies
    again. The returned copy never mutates ``env``.
    """
    out = {str(k): str(v) for k, v in (env or {}).items()}
    normalized = normalize_tool_search(value)
    if normalized is None:
        out.pop(TOOL_SEARCH_ENV, None)
    else:
        out[TOOL_SEARCH_ENV] = normalized
    return out


def normalize_surface(value) -> Optional[str]:
    """``value`` as the canonical ``CLAUNCH_MCP_SURFACE`` setting, or ``None``.

    ``None`` (or an empty string) removes the session override. ``legacy``
    and ``eco`` are accepted case-insensitively; anything else raises
    :class:`ValueError`.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("CLAUNCH_MCP_SURFACE must be legacy, eco, or null")
    text = str(value).strip().lower()
    if not text:
        return None
    if text in _SURFACES:
        return text
    raise ValueError("CLAUNCH_MCP_SURFACE must be legacy, eco, or null")


def parse_surface(body) -> Optional[str]:
    """The ``{"value": ...}`` body of the session surface restart route."""
    if not isinstance(body, Mapping) or "value" not in body:
        raise ValueError("mcp_surface is {'value': 'legacy'|'eco'|null}")
    return normalize_surface(body.get("value"))


def parse_mcp_settings(body) -> Dict[str, Optional[str]]:
    """The combined MCP settings body of the session restart route.

    ``value`` is ENABLE_TOOL_SEARCH and ``surface`` is CLAUNCH_MCP_SURFACE;
    either may be omitted to leave that setting as it is. At least one must
    be present. The returned keys match :meth:`SessionManager.mcp_settings`.
    """
    if not isinstance(body, Mapping):
        raise ValueError("expected {'value': ..., 'surface': ...}")
    out: Dict[str, Optional[str]] = {}
    if "value" in body:
        out["tool_search"] = normalize_tool_search(body.get("value"))
    if "surface" in body:
        out["surface"] = normalize_surface(body.get("surface"))
    if not out:
        raise ValueError(
            "body must carry 'value' (ENABLE_TOOL_SEARCH) and/or 'surface' "
            "(CLAUNCH_MCP_SURFACE)"
        )
    return out


def with_surface(
    env: Optional[Mapping[str, str]], *, value
) -> Dict[str, str]:
    """``env`` with the session's CLAUNCH_MCP_SURFACE answer written into it.

    ``value=None`` removes the session's own key so the profile's env and the
    default rule apply again. The returned copy never mutates ``env``.
    """
    out = {str(k): str(v) for k, v in (env or {}).items()}
    normalized = normalize_surface(value)
    if normalized is None:
        out.pop(SURFACE_ENV, None)
    else:
        out[SURFACE_ENV] = normalized
    return out


def effective_surface_setting(
    session_env: Optional[Mapping[str, str]],
    profile_env: Optional[Mapping[str, str]],
    template_env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[str], str]:
    """``(value, source)`` of an explicit CLAUNCH_MCP_SURFACE for a session.

    Session env wins over profile env, which wins over the template's env —
    the same layering the launch applies (runner.child_env). When none
    declares a valid choice the source is ``"tool-search"``: the surface
    comes from the ENABLE_TOOL_SEARCH default rule.
    """
    for env, source in (
        (session_env, "session"),
        (profile_env, "profile"),
        (template_env, "template"),
    ):
        raw = (env or {}).get(SURFACE_ENV)
        if raw is None or not str(raw).strip():
            continue
        text = str(raw).strip().lower()
        if text in _SURFACES:
            return text, source
        return None, "tool-search"
    return None, "tool-search"


def effective_setting(
    session_env: Optional[Mapping[str, str]],
    profile_env: Optional[Mapping[str, str]],
    template_env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[str], str]:
    """``(value, source)`` of ENABLE_TOOL_SEARCH for a session.

    The session's own env is the last launch layer and wins; then the
    profile's env; then the template's env; with none, ``(None, "default")``
    (Claude Code's auto behaviour). An empty value counts as unset, as the
    launcher layers a profile env over another.
    """
    for env, source in (
        (session_env, "session"),
        (profile_env, "profile"),
        (template_env, "template"),
    ):
        raw = (env or {}).get(TOOL_SEARCH_ENV)
        if raw is not None and str(raw).strip():
            return str(raw).strip().lower(), source
    return None, "default"


# --------------------------------------------------------------------------- #
# mode selection
# --------------------------------------------------------------------------- #
def resolve_surface(env) -> str:
    """The surface for the caller whose environment ``env`` describes.

    ``env`` is a mapping or a callable taking a variable name (as
    :meth:`request_context.RequestContext.getenv` is). An explicit
    ``CLAUNCH_MCP_SURFACE=legacy|eco`` selects that surface regardless of
    tool search. When it is unset or invalid, tool search off selects the
    compact eco surface and every other value keeps legacy.
    """
    getter = env if callable(env) else (lambda name: (env or {}).get(name))
    explicit = str(getter(SURFACE_ENV) or "").strip().lower()
    if explicit in _SURFACES:
        return explicit
    if str(getter(TOOL_SEARCH_ENV) or "").strip().lower() in _DISABLED:
        return ECO
    return LEGACY


# --------------------------------------------------------------------------- #
# eco surface
# --------------------------------------------------------------------------- #
def _owner_map(owners) -> Dict[str, str]:
    return {str(name): str(family) for name, family in (owners or ())}


def _visible_catalog(
    tools: Sequence[Mapping], owners=None
) -> List[Tuple[Mapping, str]]:
    owner = _owner_map(owners)
    out = []
    for tool in tools:
        name = str(tool.get("name") or "")
        if not name:
            continue
        out.append((tool, owner.get(name, "claunch")))
    return out


def eco_tools(tools: Sequence[Mapping], owners=None) -> List[dict]:
    """The two eco tools, built from the caller's visible legacy tool list.

    Nothing in their schemas names a legacy tool: the catalog itself is
    :func:`help_payload`, read from the same ``tools`` on every request, so
    the legacy and eco surfaces cannot drift apart.
    """
    # The arguments are accepted for symmetry with the legacy surface (hidden
    # tools are filtered before this call); building the two static schemas
    # here keeps one place that owns them.
    del tools, owners
    return [dict(_HELP_TOOL), dict(_CALL_TOOL)]


def _short(text, limit: int = 160) -> str:
    line = " ".join(str(text or "").split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _required(tool: Mapping) -> List[str]:
    schema = tool.get("inputSchema") if isinstance(tool, Mapping) else None
    if not isinstance(schema, Mapping):
        return []
    required = schema.get("required")
    return [str(x) for x in required] if isinstance(required, (list, tuple)) else []


def help_payload(args, tools: Sequence[Mapping], owners=None) -> dict:
    """What the eco ``help`` tool answers.

    No argument lists every family with its tool names; ``family`` lists
    that family's tools with a one-line description and their required
    arguments; ``tool`` returns that one tool's full description and input
    schema. Only the caller's visible tools are ever named.
    """
    catalog = _visible_catalog(tools, owners)
    by_name = {str(tool.get("name")): (tool, family) for tool, family in catalog}
    arguments = args if isinstance(args, Mapping) else {}
    tool_name = str(arguments.get("tool") or "").strip()
    family_name = str(arguments.get("family") or "").strip()

    if tool_name:
        found = by_name.get(tool_name)
        if found is None:
            return {
                "error": f"unknown tool {tool_name!r}",
                "hint": "call help with no arguments for the family index",
            }
        tool, family = found
        return {
            "surface": ECO,
            "family": family,
            "tool": tool_name,
            "description": tool.get("description") or "",
            "inputSchema": tool.get("inputSchema") or {"type": "object"},
        }

    families: Dict[str, List[Tuple[str, Mapping]]] = {}
    for tool, family in catalog:
        families.setdefault(family, []).append((str(tool.get("name")), tool))

    if family_name:
        members = families.get(family_name)
        if members is None:
            return {
                "error": f"unknown family {family_name!r}",
                "families": sorted(families),
            }
        return {
            "surface": ECO,
            "family": family_name,
            "tools": [
                {
                    "name": name,
                    "description": _short(tool.get("description")),
                    "required": _required(tool),
                }
                for name, tool in sorted(members)
            ],
        }

    return {
        "surface": ECO,
        "tool_count": len(catalog),
        "families": [
            {
                "family": family,
                "count": len(members),
                "tools": sorted(name for name, _ in members),
            }
            for family, members in sorted(families.items())
        ],
        "hint": (
            "help {family: <name>} for one-liners, {tool: <name>} for full "
            "schema, then call {tool: <name>, arguments: {...}}"
        ),
    }


# --------------------------------------------------------------------------- #
# surface metrics (what the detail panel shows)
# --------------------------------------------------------------------------- #
def serialized(tools: Iterable[Mapping]) -> str:
    """The tools array as one JSON string, compact and deterministic."""
    return json.dumps(list(tools), ensure_ascii=False, separators=(",", ":"))


def estimate_tokens(text: str) -> int:
    """A rough token count, the same rule the session stats use.

    Four ASCII characters per token, one token per non-ASCII character. This
    is an estimate for comparing surfaces, not a tokenizer run.
    """
    ascii_n = sum(1 for ch in text if ord(ch) < 128)
    return int(round(ascii_n / 4 + (len(text) - ascii_n)))


def metrics(tools: Sequence[Mapping]) -> dict:
    """Count, character size, estimated tokens and fingerprint of a surface."""
    text = serialized(tools)
    return {
        "tools": len(tools),
        "chars": len(text),
        "tokens": estimate_tokens(text),
        "fingerprint": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }
