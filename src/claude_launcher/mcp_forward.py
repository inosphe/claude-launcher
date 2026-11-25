"""What ``claunch mcp`` and the daemon agree on when a tool call is forwarded.

claunch-2tt2r moves tool execution from each session's stdio server into the
daemon. Stage 2 (claunch-2tt2r.1) forwards a fixed set of tools,
:data:`FORWARD`. Every other tool still runs in the stdio process, as it did
before. This module is the contract both ends read: the tool lists, the
protocol version, the session token and the envelope checks. It imports only
the standard library, so the proxy can keep it after stage 4 removes the
tool code from the proxy.

The session token (:func:`session_token`) is an HMAC of the session name,
keyed by the daemon's API token. The daemon writes it into the session's
environment as :data:`TOKEN_ENV` when it builds the session, and refuses an
envelope whose session and token disagree. **It does not stop a session from
claiming to be another one on purpose:** a session runs as the same OS user
as the daemon and can read the daemon's token file, so it can compute any
session's token (397do DESIGN ADDENDUM A5). What it stops is an attribution
error: a proxy or tool bug that puts the wrong session name in the envelope,
or a process that inherited another session's environment. Refusing a
deliberate impersonation needs the daemon token kept out of the sessions'
reach, which is a separate decision.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Dict, Iterable, List, Mapping

#: The envelope protocol this code speaks. A daemon that does not support the
#: proxy's version answers 409 ``protocol``, and the proxy runs the call
#: locally (stages 2-3, while the proxy still has the tool code; A1).
PROTOCOL = 1
#: The protocol versions the daemon accepts.
SUPPORTED = (1,)

#: The session's MCP token, set by the daemon on the session's environment
#: (``daemon/harness.py``) and scrubbed from anything the session starts
#: (``session_env.CLAUNCH_SESSION_ENV``): a child that kept its parent's token
#: would act under the parent's name.
TOKEN_ENV = "CLAUNCH_MCP_TOKEN"
#: Set to ``1`` in a session to run every tool locally, forwarding nothing
#: (the stage 1-3 rollback switch, A1).
LOCAL_ENV = "CLAUNCH_MCP_LOCAL"

#: The tools the stdio proxy sends to the daemon in stage 2. These are short
#: reads, plus ``send`` (mesh send), a write that goes through the daemon path
#: so the actor of a write can be measured there (A7 (a), parent review
#: th-15a801). Long waits are left out on purpose: ``wait``,
#: ``await_connect``, ``timer`` and ``await_daemon_restart`` hold a pool
#: worker for minutes, as does ``flow_report`` when it runs a verify. They
#: stay local until stage 3 rewrites them as waits that hold no thread.
FORWARD = frozenset({
    "members",
    "history",
    "glossary_search",
    "knowledge_search",
    "category_search",
    "plan_get",
    "thread_read",
    "send",
})

#: The forwarded tools the proxy calls a second time, once, when the
#: daemon connection drops mid-call (A4 as corrected in m-1a7b44a1). Only
#: tools whose second call changes nothing: no journal entry, board write,
#: thread mark or plan revision. ``flow_status`` (its answer can tick the
#: engine), ``plan_get`` and ``thread_read`` are left out. Every other tool
#: -- above all ``send`` -- ends with :data:`LOST_MESSAGE` instead, because
#: repeating a write that may already have happened sends it twice.
RETRY_ON_DISCONNECT = frozenset({
    "members",
    "glossary_search",
    "knowledge_search",
    "category_search",
})

LOST_MESSAGE = ("daemon connection lost during call; the call may or may not have "
                "taken effect -- check before retrying")

#: Variables that place a process in one launcher home and one daemon
#: instance. A call is refused when the caller's value differs from the
#: daemon's: run in the daemon, it would read and write the daemon's home,
#: not the caller's (a test's isolated home writing into the real one --
#: STAGE 2 INPUT 1 and 2).
INSTANCE_ENV = (
    "CLAUDE_LAUNCHER_HOME",
    "CLAUDE_LAUNCHER_SEED",
    "CLAUNCH_TEST_REAL_HOMES",
    "CLAUNCH_DAEMON",
    "CLAUNCH_INSTANCE_BASE",
)

#: Seconds between the proxy's connection heartbeats, and how long the daemon
#: waits past the last one before it cancels the connection's calls (A4: a
#: 10 s grace after the stream drops).
HEARTBEAT_INTERVAL = 2.0
HEARTBEAT_GRACE = 10.0


def session_token(key: str, session: str) -> str:
    """The MCP token of ``session`` under the daemon key ``key``."""
    digest = hmac.new(key.encode("utf-8"), b"claunch-mcp-session\0" + session.encode("utf-8"),
                      hashlib.sha256)
    return digest.hexdigest()


def token_matches(key: str, session: str, token: str) -> bool:
    return bool(session and token) and hmac.compare_digest(session_token(key, session), token)


def instance_mismatch(caller: Mapping[str, str], daemon: Mapping[str, str]) -> List[str]:
    """The :data:`INSTANCE_ENV` names whose value differs between the two
    environments (unset and empty count as the same). Names only: the values
    are paths of the caller's machine layout and stay out of the answer."""
    return [name for name in INSTANCE_ENV
            if (caller.get(name) or "") != (daemon.get(name) or "")]


def env_hash(env: Mapping[str, str]) -> str:
    """The snapshot key of an environment: sha256 over its sorted items."""
    h = hashlib.sha256()
    for name in sorted(env):
        h.update(name.encode("utf-8", "surrogateescape"))
        h.update(b"\0")
        h.update(str(env[name]).encode("utf-8", "surrogateescape"))
        h.update(b"\0")
    return h.hexdigest()


def short(digest: str) -> str:
    """The form of a snapshot key that may appear in a log or an error: 8 chars."""
    return (digest or "")[:8]


def plain_env(env: Iterable) -> Dict[str, str]:
    """``env`` as a str->str dict (an ``os.environ`` copy, a JSON object)."""
    return {str(k): str(v) for k, v in dict(env).items()}
