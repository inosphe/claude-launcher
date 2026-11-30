"""Who did it: the actor recorded on a session's creation and on its ending.

A session record answers two questions a reader of the rail asks and the
process itself cannot: who started this one (``SessionDef.created_by``), and
who ended it (``Session.ended_by``). Both hold an *actor*, a small dict:

``{"kind": <kind>, "name"?: <session or run owner>, "via"?: <surface>,
"reason"?: <word>}``

Kinds:

- ``user``   -- a person: the dashboard (``via: web``, a cookie request) or a
  shell that is not a managed session's (``via: cli``, a bearer request with
  no actor header).
- ``agent``  -- a managed session acting through the CLI or an MCP tool from
  its own shell; ``name`` is that session.
- ``cflow``  -- a workflow run's machinery (kill-on-end, a reviewer reap, a
  v2 delegation's spawn or an orphan reap); ``name`` is the run's session.
- ``daemon`` -- the daemon on its own account (an idle hold, a deep-think
  sweep, a simulation runner); ``reason`` says which.
- ``self``   -- the session's own program ended (``/exit``, a crash); only
  an ending has it.
- ``os``     -- the machine went down around it (``manager.ended_by_os``).

The HTTP layer has one shared token, so a request names its actor itself:
:data:`HEADER` carries ``<kind>[:<name>]``. ``daemon_client`` sends
``agent:<$CLAUNCH_SESSION>`` from inside a managed session, and the daemon's
own calls to its routes send ``cflow:<owner>``. A request that names a
session in :data:`SESSION_HEADER` instead (``X-Claunch-Session``, the header
the MCP transport carries) declares the same agent -- an agent's direct HTTP
fallback used to send only that header and was read as the person
(claunch-lgpaw). Without either header a cookie-authenticated request is the
dashboard and a bearer one is a person's shell. That is a declaration, not
proof -- the same token can send any header -- and it is read as one: the
record says who the request said it was (see
claunch-actor-declared-not-proven-vs48 for the same limit on the mesh link
routes).
"""

from __future__ import annotations

import logging
from typing import Any, Mapping, Optional
from claude_launcher import request_context

log = logging.getLogger(__name__)

HEADER = "X-Claunch-Actor"
#: The header a session's MCP transport carries (``daemon/mcp_endpoint``'s
#: ``SESSION_HEADER``, same spelling). A request naming a session here is
#: that session acting as an agent -- the same declaration as
#: :data:`HEADER` ``agent:<session>``. The direct-HTTP fallback an agent
#: writes after losing MCP sends this one alone, so the judgement reads it
#: (claunch-lgpaw).
SESSION_HEADER = "X-Claunch-Session"
#: Sent by ``daemon_client`` on a request made from inside a forwarded MCP
#: call (``request_context.in_call_scope``, daemon/mcp_endpoint.py). Such a
#: request is the daemon acting for a session, so it must declare that
#: session: without :data:`HEADER` it would be read as a person's shell
#: (``from_request``) and get a person's authority. The auth middleware
#: refuses it instead (A7 (d), claunch-2tt2r.1).
MCP_CALL_HEADER = "X-Claunch-Mcp-Call"

USER = "user"
AGENT = "agent"
CFLOW = "cflow"
DAEMON = "daemon"
SELF = "self"
OS = "os"

KINDS = (USER, AGENT, CFLOW, DAEMON, SELF, OS)
#: The kinds a request may declare in :data:`HEADER`. ``self`` and ``os``
#: are observed by the exit funnel, never claimed.
REQUEST_KINDS = (USER, AGENT, CFLOW, DAEMON)

VIA_WEB = "web"
VIA_CLI = "cli"

#: request[...] key the auth middleware sets to how the request authenticated.
AUTH_VIA_KEY = "claunch_auth_via"
AUTH_COOKIE = "cookie"
AUTH_BEARER = "bearer"

_FIELDS = ("name", "via", "reason")
_MAX = 120


def make(kind: str, name: Optional[str] = None, *, via: Optional[str] = None,
         reason: Optional[str] = None) -> dict:
    actor = {"kind": kind}
    for key, value in (("name", name), ("via", via), ("reason", reason)):
        if value:
            actor[key] = str(value)[:_MAX]
    return actor


def coerce(value: Any) -> Optional[dict]:
    """A stored or supplied actor, normalised; None for anything else."""
    if not isinstance(value, Mapping):
        return None
    kind = value.get("kind")
    if kind not in KINDS:
        return None
    return make(kind, **{k: value.get(k) for k in _FIELDS if isinstance(value.get(k), str)})


def parse_header(value: Optional[str]) -> Optional[dict]:
    """``<kind>[:<name>]`` -> an actor, or None when absent or malformed."""
    value = (value or "").strip()
    if not value:
        return None
    kind, _, name = value.partition(":")
    kind = kind.strip().lower()
    if kind not in REQUEST_KINDS:
        return None
    return make(kind, name.strip() or None)


def header_value(kind: str, name: Optional[str] = None) -> str:
    return f"{kind}:{name}" if name else kind


def env_header(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """What ``daemon_client`` declares by default: the managed session whose
    shell this is, or nothing (a person's own shell)."""
    session = ((env if env is not None else request_context.environ_view()).get("CLAUNCH_SESSION") or "").strip()
    return header_value(AGENT, session) if session else None


def mcp_call_refusal(headers) -> Optional[str]:
    """Why a request from inside a forwarded MCP call is refused, or None.

    It must declare an agent actor with a session name; anything else would
    be judged as the user (no header) or as the daemon's own machinery."""
    if not (headers.get(MCP_CALL_HEADER) or "").strip():
        return None
    declared = parse_header(headers.get(HEADER))
    if declared is None or declared["kind"] != AGENT or not declared.get("name"):
        return (f"a request from inside an MCP call must declare its session in {HEADER} "
                f"(agent:<session>); refused rather than judged as the user")
    return None


class UndeclaredActor(Exception):
    """A bearer request that must declare an actor and names none.

    Raised by :func:`for_request` with ``require_declaration=True``; the route
    turns it into its 400 (threads_api.actor_of, claunch-lgpaw). A cookie
    request is never refused: it is the dashboard's own write.
    """


def _auth_via(request) -> Optional[str]:
    """How the request authenticated: what the middleware recorded, or (for a
    route served without it, as the thread tests do) the header it brought."""
    try:
        via = request.get(AUTH_VIA_KEY)
    except Exception:  # noqa: BLE001 -- a test double without a mapping
        via = None
    if via is None:
        try:
            auth = (getattr(request, "headers", None) or {}).get("Authorization", "")
        except Exception:  # noqa: BLE001
            auth = ""
        if str(auth).startswith("Bearer "):
            via = AUTH_BEARER
    return via


def from_request(request) -> dict:
    """The actor behind an API request (see the module docstring)."""
    headers = getattr(request, "headers", None) or {}
    declared = parse_header(headers.get(HEADER))
    if declared is not None:
        return declared
    via = _auth_via(request)
    return make(USER, via=VIA_WEB if via == AUTH_COOKIE else VIA_CLI)


def _named(actor: Optional[dict]) -> Optional[dict]:
    """A declaration, or None for one that could only fold to the person.

    ``agent``/``cflow`` without a name is malformed -- ``name_of`` records it
    as ``user``, so reading it as a declaration is how a header-dropping
    client stayed hidden (claunch-lgpaw). Dropping it here lets the next axis
    (the session header, then the body) answer; when nothing else does, the
    request is the person as before. ``user`` and ``daemon`` name no session
    by design and are kept."""
    if actor is None:
        return None
    if actor.get("kind") in (AGENT, CFLOW) and not actor.get("name"):
        return None
    return actor


def _note_mismatch(declared: dict, session_actor: Optional[dict]) -> None:
    """One line when both declarations name different things (claunch-lgpaw).

    The names only: a request body is not read here and is never logged."""
    if session_actor is None:
        return
    first = declared.get("name") or declared.get("kind")
    second = session_actor.get("name")
    if not second or first == second:
        return
    log.info("actor-mismatch: %s names %s, %s names %s; using %s",
             HEADER, first, SESSION_HEADER, second, HEADER)


def for_request(request, body: Any = None, *, field: str = "session",
                require_declaration: bool = False) -> dict:
    """The actor behind an API request that may also name one in its body.

    The order is the rule (claunch-ra1vt, claunch-lgpaw):

    1. the actor declared in :data:`HEADER` -- the canonical answer, and the
       one ``daemon_client`` gives for a managed session;
    2. the session named in :data:`SESSION_HEADER` -- the same declaration,
       and what an agent's direct-HTTP fallback sends when it has lost MCP.
       Both together and disagreeing are logged once and :data:`HEADER` wins;
    3. the writer named in the JSON body's ``field`` (``session`` by default;
       ``plan_api`` passes ``by`` because there ``session`` is whose plan it
       is), judged as that session acting as an agent, claunch-ra1vt.1.
       Routes that read a body may carry it there; before this
       function, a request with no header and no body session fell to the
       person's branch below, so one of our own callers that left the field
       out was promoted to the user;
    4. :func:`from_request`'s fallback: a cookie request is the dashboard and
       a bearer one is a person's shell, both ``user``.

    ``require_declaration`` is for the routes whose writes must not be
    recorded as the person by accident -- the message post, whose author the
    store keeps (``threads_api.h_post``, claunch-lgpaw): a bearer request
    that reaches the fallback raises :class:`UndeclaredActor` instead. A
    cookie request still falls through -- the dashboard is the person.

    This undoes accidental promotions of our own callers; it is not a
    boundary. The headers are declarations and the same token can send any of
    them (see the module docstring)."""
    headers = getattr(request, "headers", None) or {}
    declared = _named(parse_header(headers.get(HEADER)))
    session = str(headers.get(SESSION_HEADER) or "").strip() if headers else ""
    session_actor = make(AGENT, session) if session else None
    if declared is not None:
        _note_mismatch(declared, session_actor)
        return declared
    if session_actor is not None:
        return session_actor
    named = body.get(field) if isinstance(body, Mapping) else None
    if isinstance(named, str) and named.strip():
        return make(AGENT, named.strip())
    if require_declaration and _auth_via(request) == AUTH_BEARER:
        raise UndeclaredActor(
            "a bearer request that posts a message must declare its actor: send "
            f"{HEADER}: agent:<session>, or {SESSION_HEADER}: <session>, or name "
            "session in the body (claunch-lgpaw)")
    return from_request(request)


def name_of(actor: Optional[Mapping]) -> str:
    """The string a store records for an actor: the session it names, or
    ``user`` when it names none (the person, and the kinds that carry no
    session). Routes that hand an actor to a store as a bare string use
    this, so the merged judgement above reaches them."""
    actor = coerce(actor)
    name = actor.get("name") if actor is not None else None
    return name if name else USER


def with_reason(actor: Optional[dict], reason: Optional[str]) -> Optional[dict]:
    if actor is None or not reason or actor.get("reason"):
        return actor
    return {**actor, "reason": str(reason)[:_MAX]}


def note(session, by: Optional[dict]) -> None:
    """Record who asked for ``session``'s ending before the caller signals
    it (``Session.note_ender``: the first asker wins). A stand-in session
    without the method records nothing."""
    method = getattr(session, "note_ender", None)
    if method is not None and by:
        method(by)


def label(actor: Optional[Mapping]) -> str:
    """One short phrase for logs and events: ``user (web)``, ``agent s12``."""
    actor = coerce(actor)
    if actor is None:
        return "unknown"
    text = actor["kind"]
    if actor.get("name"):
        text += f" {actor['name']}"
    if actor.get("via"):
        text += f" ({actor['via']})"
    if actor.get("reason"):
        text += f" [{actor['reason']}]"
    return text
