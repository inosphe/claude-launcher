"""The board host's side of remote board access: a ``bd serve`` over loopback.

A daemon on another machine cannot reach this one's board. The relay link it
holds carries HTTP to *this daemon's own routes* and nowhere else (the uplink
dials its own port, and the peer surface has no pass-through proxy), so the
board host has to answer on its own behalf: the ``/peer/beads/*`` route in
``daemon/mesh.py`` authenticates the caller, and this module does the reaching.

What it reaches is ``bd serve``, bound to loopback on the board's own host.
That is the whole topology, and it is why there is no TLS story here: the
relay terminates ``wss://`` on the outside and the hop from this daemon to
``bd serve`` never leaves the machine.

Three things decide what a call may touch, and each answers a different
question:

- **which board** — the board NAME from the route, resolved through
  :func:`beads_db.configured`, the same registry the Settings page edits. An
  unknown name is refused; it is not looked up in the filesystem and not
  defaulted to the daemon's own board. The scope is the board, not a session
  and not mesh membership: membership is already the axis the caller was
  admitted on (one layer up, ``_check_link_token`` plus ``_inbound``), and a
  board exists whether or not its owner shares a mesh with the caller.
- **which operation** — a whitelist. The operations the call policy refuses
  (``issues.sweep`` and friends) are refused HERE, in front of the request,
  so the tracker's own token is never the only thing between a remote caller
  and an unrecoverable delete. The check reads
  :func:`cli_beads.call_policy_operation_reason`, so there is one policy and
  not two.
- **what host header** — ``bd serve``'s DNS-rebinding check answers only to
  loopback spellings and the address it bound. The relay bridge passes
  ``Host`` through unchanged and its default is a machine name, so bd would
  400 every call; the relay says :data:`LOOPBACK_HOST` instead.

Nothing here is a general HTTP proxy. Every call is one named operation on
one named board, composed from typed fields.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import socket
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlencode, urlsplit

from .. import beads_db, cli_beads, file_carry, store, workspaces

log = logging.getLogger(__name__)

#: The ``Host`` a loopback ``bd serve`` accepts. Measured on bd 1.3.4: the
#: accepted spellings are the loopback names and the bind address, and the
#: port is part of the spelling it matches.
LOOPBACK_HOST = "127.0.0.1"

#: Where the board host runs ``bd serve``. Operator-set: the port is theirs.
ADDR_ENV = "CLAUNCH_BEADS_SERVE_ADDR"
DEFAULT_ADDR = "127.0.0.1:47305"

#: The bearer token ``bd serve`` was started with (``--auth-token-file``).
#:
#: A SEPARATE secret from the relay's backend token: that one registers a
#: backend with the relay, this one authorizes a tracker operation. Read from
#: the file on every call rather than cached, because bd re-reads its own copy
#: while it runs (that is how its rotation works) and a daemon holding a stale
#: line would start answering 401 after a rotation it could have followed.
TOKEN_ENV = "CLAUNCH_BEADS_SERVE_TOKEN_FILE"

#: How long one tracker call may take. The caller is a peer request on a
#: bridged stream with its own timeout; this bounds the inner hop so a hung bd
#: answers as an error instead of holding the bridge open.
CALL_TIMEOUT = 20.0

#: ``(route, url) -> None``, called when a call to a board's ``bd serve``
#: timed out on the socket -- the serve accepted the connection (or not even
#: that) and did not answer inside :data:`CALL_TIMEOUT`. ``url`` is the
#: address stored under ``beads.bd_serve.<board>``, the one the daemon's
#: :class:`ServeManager` started and wrote back (claunch-dbrdd).
#:
#: ``api.build_app`` sets it to the daemon's stuck-serve recovery, the same
#: one a local read's timeout reaches (``Board._on_serve_wedged`` ->
#: ``ServeManager.recover_wedged``). Before this a board read only through
#: the relay stayed stuck: every peer call waited 20 s and answered 400, and
#: nothing restarted the serve. ``None`` (a bare test, a tool) does nothing.
#: Called from the relay's worker thread, so it must return at once.
SERVE_TIMEOUT_HOOK = None

#: Idle stop and on-demand start on the board host (claunch-k0cs6.1).
#:
#: ``SERVE_ENSURE_HOOK(route) -> None`` starts the board's serve again when
#: the idle clock stopped it, before a peer call is sent to it. ``SERVE_USED_HOOK
#: (board) -> None`` marks the board's serve as in use; the readiness probe
#: (``ready``) does not mark it, so polling never keeps a serve alive.
#: ``SERVE_IDLE_HOOK(board) -> bool`` answers whether the board's serve was
#: stopped by the idle clock and would start on demand; the readiness probe
#: then answers success without waking it. ``api.build_app`` sets all three;
#: ``None`` keeps the plain "send to the address" behaviour.
SERVE_ENSURE_HOOK = None
SERVE_USED_HOOK = None
SERVE_IDLE_HOOK = None

#: Readiness probe. ``/healthz`` is LIVENESS only -- it answers from the
#: process and never touches the database, so it stays green while the board
#: is unreachable. This is the operation that answers "is the board readable".
READY_PATH = "/v0/beads/ready?limit=1"


class RelayError(Exception):
    """A board call the relay refused or could not complete.

    Carries a :attr:`reason` from :data:`REASONS` so a view can say WHICH
    layer failed. That distinction is the point: :meth:`Board.available` is a
    bool (twelve callers depend on the shape and none of them asked to change
    it), so "br is not installed", "no relay link", "the board host has no
    such route", "bd serve is not ready" and "unauthorized" would otherwise
    all arrive as the same ``False`` -- and the one thing an operator needs
    when a remote board vanishes is which of those it is.
    """

    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason
        self.detail = detail
        super().__init__(detail or reason)


class BoardRouteUnknown(RelayError):
    """The named board is not in this daemon's registry.

    A 400 at the route: the request names a board this host does not have,
    which is a malformed request (a typo, or a name from another host's
    settings), not a permission the caller could be granted.
    """

    def __init__(self, board: str):
        self.board = board
        known = ", ".join(
            sorted(beads_db.all_configured().keys()
                   | {ws.name for ws in workspaces.list_all()})
        ) or "none"
        super().__init__(
            "unknown_board",
            f"no board named {board!r} on this daemon — boards are the "
            f"registered workspaces and the 'beads.boards.<name>' settings "
            f"this host configured ({known})",
        )


class BoardRouteRemote(RelayError):
    """The board is DECLARED REMOTE here, so this daemon does not host it.

    ``beads.remote.<board>`` names another machine as the board's host
    (claunch-jydvt ①). This daemon therefore has no route to hand out for it:
    the files are over there, and the local path the registry would otherwise
    compute is the one the declaration said to stop using.

    Refused rather than silently routed onward. Handing the caller a hop to
    the peer would make one relay call into two, and the peer's answer (its
    own gate, its own link) is not this daemon's to promise. The operator
    who wants the board served from the other machine points the CALLER at
    that machine; a host that forwards would hide which link was actually
    broken.

    Carried to the caller as the wire reason ``remote_board`` — a different
    word from ``unknown_board`` on purpose: "nobody here has that name" and
    "we know that name and it lives elsewhere" send an operator to two
    different places.
    """

    def __init__(self, board: str, machine: str):
        self.board = board
        self.machine = machine
        super().__init__(
            "remote_board",
            f"board {board!r} is hosted by {machine!r} according to this "
            f"daemon's 'beads.remote' settings — ask {machine!r} for it, not "
            f"this daemon",
        )


class BoardRouteNotAllowed(RelayError):
    """The board exists here, but no relay row is configured to hand it out.

    A 400 at the route, like every other ``MeshError``: the board is real and
    nothing about the request is malformed — the operator simply has not
    opted this machine in to serving it (``daemon.relays[].allow_boards``,
    claunch-6hhbz.2 contract ②) — but the refusal travels as a
    ``MeshError`` (``mesh.peer_beads_accept``) and the route's central arm
    maps that to 400 (``api.error_middleware``). The caller tells this apart
    from an unknown board by the STATUS-INDEPENDENT wire reason
    ``refused`` ("remote: refused by policy"): the same word the call policy
    uses for a refused operation, because from the caller's side the two are
    one answer — this host will not do it.

    Measured, not assumed: ``tests/test_peer_beads_relay.py``'s
    ``test_the_route_answers_400_and_the_refused_wire_reason`` drives the
    real handler through ``TestClient`` and reads the status off the wire.

    Since claunch-0rz8h there are TWO doors and the message says which one
    was shut. The wire reason stays ``refused`` for both — from the caller's
    side "this host will not do that" is one answer — but an operator reading
    the detail needs to know whether to tick ``allow_boards`` or
    ``allow_writes``, and "refused by policy" alone sends them to the wrong
    key: a board can be readable and still not writable, which is the normal
    state after this change.
    """

    def __init__(self, board: str, relay: Optional[str] = None,
                 operation: Optional[str] = None):
        self.board = board
        self.relay = relay
        self.operation = operation
        where = f"relay {relay!r}" if relay else "no configured relay"
        if operation is not None and is_write(operation):
            what = (
                f"'{operation}' on board {board!r} is a WRITE, and {where} "
                f"does not name it in 'daemon.relays[].allow_writes' "
                f"(the key is off by default, and a board is writable only "
                f"while it is also listed under 'allow_boards')"
            )
        else:
            what = (
                f"board {board!r} exists on this host, but no relay may hand "
                f"it out ({where} does not name it) — a board goes out only "
                f"when 'daemon.relays[].allow_boards' names it (the key is "
                f"off by default)"
            )
        super().__init__("refused", what)


#: ``bd serve``'s detail for an issue id the board does not hold (measured,
#: bd 1.3.4: ``GET /v0/beads/issues/<id>`` answers 404 ``{"code":
#: "not_found", "detail": "no issue or wisp with that id"}``). An unknown
#: route is ALSO 404 ``not_found`` (detail ``no such route on this server``),
#: so this phrase is what :meth:`BoardRoute._send` splits the two on.
ISSUE_NOT_FOUND_DETAIL = "no issue or wisp with that id"


#: Every reason, spelled as the view prints it. The spelling is part of the
#: contract: an operator greps for these to tell a missing binary from a dead
#: link from a board route that was never added.
REASONS = {
    "local_missing": "local: br is not installed",
    "no_link": "remote: no relay link to {machine}",
    "duplicate": "remote: {machine} is registered on more than one relay",
    "no_route": "remote: {machine} has no board route",
    "not_found": "remote: board {board} has no such issue",
    "not_ready": "remote: bd serve not ready",
    "unauthorized": "remote: unauthorized",
    "unreachable": "remote: bd serve unreachable",
    "unknown_board": "remote: unknown board {board}",
    "remote_board": "remote: board {board} is hosted by {machine}",
    "refused": "remote: refused by policy",
}


def reason_text(reason: str, **fields) -> str:
    """One reason's line for a view, or the reason name when it has no line."""
    template = REASONS.get(reason)
    if template is None:
        return reason
    try:
        return template.format(**fields)
    except KeyError:
        return template


#: How :class:`RelayError`'s reason survives the trip back to the caller.
#:
#: The answer crosses two hops that only carry TEXT: the board host turns the
#: error into ``MeshError(str(exc))`` and the worker's transport turns it into
#: an exception whose message is all it has. Without a marker the caller has
#: to re-guess the layer from prose, and guessing collapsed 401, 503 and 404
#: into one label (unauthorized / not_ready / no_route all read as "no board
#: route", measured). So the reason rides in the message as this token and
#: :func:`reason_of` reads it back.
#:
#: A token rather than a new error field because the hop that loses structure
#: is ours and the hop after it is HTTP: a field on the exception would not
#: survive either, and JSON-enveloping every peer error is a wider change than
#: this contract needs.
WIRE_PREFIX = "[[beads-reason:"
WIRE_SUFFIX = "]]"


def wire_reason(exc: "RelayError") -> str:
    """``exc``'s message with its reason made machine-readable for the peer."""
    detail = exc.detail or exc.reason
    return f"{WIRE_PREFIX}{exc.reason}{WIRE_SUFFIX} {detail}"


def reason_of(text: str) -> Optional[str]:
    """The FIRST reason token in ``text``, or ``None``.

    Not ``text.startswith``: measured, the hop that carries the refusal home
    wraps it. ``_wire_federation``'s ``peer_call`` raises
    ``MeshError(f"peer {machine!r} rejected {path}: {detail}")``, so the text
    that arrives at :func:`beads._remote_error` has prose in front of the
    token already. A prefix test would fall back to prose guessing on every
    real refusal -- the collapse this token exists to stop.

    First rather than last, deliberately: every hop only ADDS text in front
    of ours, so the earliest token in the message is the one this daemon's
    board host wrote. Anything later came from further down (a tracker error
    body) and is not authoritative. :func:`strip_wire` cuts it out of a body
    before it can get that far anyway.
    """
    start = text.find(WIRE_PREFIX)
    if start < 0:
        return None
    end = text.find(WIRE_SUFFIX, start + len(WIRE_PREFIX))
    if end < 0:
        return None
    return text[start + len(WIRE_PREFIX):end] or None


def strip_wire(text: str) -> str:
    """``text`` with every :func:`wire_reason` token cut out.

    The token is transport, and the view shows the message: leaving
    ``[[beads-reason:unauthorized]]`` in an error an operator reads would be
    an encoding detail leaking into what they act on.
    """
    out = []
    rest = text
    while True:
        start = rest.find(WIRE_PREFIX)
        if start < 0:
            out.append(rest)
            break
        end = rest.find(WIRE_SUFFIX, start + len(WIRE_PREFIX))
        if end < 0:
            out.append(rest)
            break
        out.append(rest[:start])
        rest = rest[end + len(WIRE_SUFFIX):]
    return "".join(out).strip()


def serve_addr(board: Optional[str] = None) -> tuple:
    """``(host, port)`` where ``board``'s ``bd serve`` listens on this host.

    The daemon starts one ``bd serve`` per board on an ephemeral port
    (``daemon.bd_serve``) and stores the address it dialled under
    ``beads.bd_serve.<board>`` -- :func:`beads_db.bd_serve_url`, the same
    setting every other reader of a local serve goes by. That address wins.
    The ``<board>/.beads/bd-serve.addr`` record is not read here: the setting
    mirrors it, and the record's reader dials before it answers.

    Only a board with no stored address falls back to :data:`ADDR_ENV`, then
    :data:`DEFAULT_ADDR`. Before this, every board went to the env/default
    address, which no daemon-started serve listens on (claunch-4t84b.1: a
    peer's read of shelter-zero-2 got "Connection refused" on 47305 while its
    serve answered on 45153).

    Read per call rather than at import: the setting and the environment both
    change while the daemon runs, and a test overrides them in the same process.
    """
    if board:
        url = beads_db.bd_serve_url(board)
        if url:
            return _loopback_addr(board, url)
    raw = (os.environ.get(ADDR_ENV) or DEFAULT_ADDR).strip()
    host, _, port = raw.rpartition(":")
    if not host or not port.isdigit():
        raise RelayError("unreachable", f"{ADDR_ENV}={raw!r} is not '<host>:<port>'")
    return host, int(port)


_LOOPBACK_NAMES = {"localhost", "127.0.0.1", "::1"}


def _loopback_addr(board: str, url: str) -> tuple:
    """``(host, port)`` of a stored ``bd serve`` URL, refused unless it is
    plain http to a loopback address -- this hop carries no TLS and must not
    leave the machine (the same rule ``daemon.beads._loopback_base`` applies
    to the daemon's own reads)."""
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower()
        port = parts.port
        loopback = host in _LOOPBACK_NAMES or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback, port = False, None
    if (not loopback or parts.scheme != "http" or port is None
            or parts.username or parts.password):
        raise RelayError(
            "unreachable",
            f"beads.bd_serve.{board}={url!r} is not loopback http '<host>:<port>'")
    return host, port


def token_value() -> Optional[str]:
    """The bearer token from the token file, or ``None`` when none is set.

    ``None`` means ``bd serve`` was started on loopback with authentication
    off -- the configuration bd's own docs call the loopback trust model. It
    is not an error, and the header is simply omitted.
    """
    path = (os.environ.get(TOKEN_ENV) or "").strip()
    if not path:
        return None
    try:
        text = Path(path).expanduser().read_text(encoding="utf-8")
    except OSError as exc:
        # A configured-but-unreadable token file is an authentication
        # failure, not "no token": letting it fall through to an anonymous
        # request would turn a broken secret mount into a silent 401 at bd.
        raise RelayError(
            "unauthorized", f"{TOKEN_ENV}={path}: {exc.strerror or exc}"
        ) from None
    for line in text.splitlines():
        line = line.strip()
        if line:
            # bd accepts one token per line and every line is valid -- that is
            # its rotation mechanism. Sending more than one is not part of the
            # protocol, so the first non-empty line is what this holds.
            return line
    raise RelayError("unauthorized", f"{TOKEN_ENV}={path} holds no token")


#: Operations the relay carries, and the request each becomes.
#:
#: ``name -> (method, path template)``. A template with ``{id}`` takes an
#: issue id from the request. A table rather than a path pass-through: the
#: caller names an OPERATION and the relay decides the URL, so an endpoint
#: this table does not name is unreachable from a peer, and the whitelist
#: above has one list to check instead of a URL grammar to reason about.
#:
#: Read operations carry no body, so ``_compose`` folds their arguments into
#: the query string. Writes are here since claunch-0rz8h: the user reversed
#: ``dec-bd-write-path-step`` (2026-11-18, "writes go through the CLI, remote
#: is read-only") with "읽기와 쓰기도 모두 api를 통해서 수행" (2026-11-20T06:32Z),
#: so the relay carries the five writes that decision opened.
#:
#: EACH WRITE'S METHOD IS MEASURED, NOT GUESSED. A wrong one here does not
#: fail loudly: ``_compose`` folds a payload into the query string only when
#: the method is GET, and ``_send`` attaches a body only when it is not. A
#: write spelled GET therefore becomes a SUCCESSFUL READ, and the caller sees
#: rc=0 and believes the write landed. ``tests/test_peer_beads_relay.py``
#: asserts the method of every entry for that reason.
#:
#: ``delete`` is deliberately ABSENT and must stay absent: the board is the
#: tracked record of what was done and erasure does not come back. The call
#: policy (``cli_beads.BOARD_CALL_ALLOWED_OPERATIONS``) refuses it too; two
#: closed doors rather than one, because this table is what composes the URL.
OPERATIONS = {
    # reads
    "ready": ("GET", "/v0/beads/ready"),
    "context": ("GET", "/v0/beads/context"),
    "list": ("GET", "/v0/beads/issues"),
    "get": ("GET", "/v0/beads/issues/{id}"),
    "stats": ("GET", "/v0/beads/stats"),
    "query": ("GET", "/v0/beads/issues:query"),
    # ``{"total": N}`` -- not ``bd count --json``'s ``{"count": N}``, and a
    # comma status list counts zero (measured, bd 1.3.4). The worker's
    # RemoteBackend normalises both; this table only names the route.
    "count": ("GET", "/v0/beads/issues:count"),
    # writes -- upstream internal/httpapi/routes.go: OpCreateIssue, OpUpdateIssue,
    # OpCloseIssue (a `:close` custom method on the issue path), OpAddComment,
    # OpAddDependencies (a `:add` custom method on the dependency collection).
    "create": ("POST", "/v0/beads/issues"),
    "update": ("PATCH", "/v0/beads/issues/{id}"),
    "close": ("POST", "/v0/beads/issues/{id}:close"),
    "comment.add": ("POST", "/v0/beads/issues/{id}/comments"),
    "dep.add": ("POST", "/v0/beads/dependencies:add"),
}

#: Reads ``bd serve`` has NO route for, answered by this host's own CLI.
#:
#: ``bd serve`` 1.3.4 answers an issue with ``comments_omitted: true`` and has
#: no comment-list route (``GET …/comments`` is a 404), so a remote caller
#: could write a comment and never read one back. The epic's decision for
#: that (claunch-6hhbz, 「원격 코멘트 조회 (b) 보드 호스트 CLI 경유」) is that
#: the board host runs ``bd comments <id> --json`` against its own board and
#: answers with the rows. claunch-6hhbz.3 needs it: the client→server dump
#: merges comments, and a merge that cannot see the server's comments can
#: only duplicate them.
#:
#: Kept in its own table rather than in :data:`OPERATIONS`, because that
#: table composes URLs and this one composes an argv -- one operation name,
#: one fixed shape (``comments <id> --json``), nothing else from the caller.
#: It is a READ: :func:`is_write` says no, so :func:`route_for` checks it
#: against ``allow_boards`` and never against ``allow_writes``.
CLI_OPERATIONS = frozenset({"comments.list", "show.many", "ready.parent", "dep.remove",
                            "export.rows"})

#: The rest of :data:`CLI_OPERATIONS` (claunch-9t9bt): the milestone commands'
#: board calls, carried in a constant number of round trips.
#:
#: - ``show.many {ids}`` -- ``bd show <ids> --include-dependents --brief-deps
#:   --include-comments --json``, the argv ``milestone.CliBoard`` reads every
#:   scope with. One host process answers up to :data:`SHOW_MANY_MAX` issues
#:   WITH their comments (measured on bd 1.3.4: each row carries
#:   ``comments``; ``bd serve``'s get answers ``comments_omitted``), so a
#:   227-scope epic is three round trips rather than two per issue. Ids are
#:   checked one by one (no leading ``-``), repeated ids are folded (bd
#:   answers a repeated id twice), and the cap is counted HERE, after the
#:   fold, not trusted to the caller.
#: - ``ready.parent {parent, limit}`` -- ``milestone.ready_args``'s fixed query,
#:   every row (``--limit 0``; ``limit`` is 0 or absent, claunch-thulc).
#: - ``dep.remove {issue, depends_on}`` -- a WRITE (:data:`WRITE_OPERATIONS`),
#:   so ``route_for`` checks it against ``allow_writes`` and
#:   :func:`_with_actor` stamps its actor; the stamped value reaches bd as
#:   ``--actor`` in the argv, where bd records it in the board's history.
#:   ``bd serve`` 1.3.4 has no dependency-remove route.
#:
#: - ``export.rows {}`` (claunch-xd5bn) -- ``bd export -o <file> --json``,
#:   the shape the board call policy allows for export, with ``<file>`` a
#:   temporary file of THIS host's (:func:`file_carry.produce`). The answer
#:   is the file's bytes (:func:`file_carry.pack`: ``content``, ``encoding``,
#:   ``bytes``, ``sha256``); the caller writes them to the path it chose.
#:   The caller sends no key at all, so no path or flag of its reaches bd.
#:   A READ: export changes nothing on the board (``daemon.beads``'s read
#:   verbs), and it runs the host's bd directly, so it answers while
#:   ``bd serve`` is down.
#:
#: The argv is fixed here for each operation; the caller supplies ids only.
SHOW_MANY_MAX = 100
SHOW_MANY_FLAGS = ("--include-dependents", "--brief-deps", "--include-comments")

#: The keys each CLI operation's payload may carry. Any other key is refused
#: (see :meth:`BoardRoute._cli`). ``actor`` on ``dep.remove`` is the one
#: :func:`_with_actor` put there, never the caller's.
CLI_KEYS = {
    "comments.list": ("id",),
    "show.many": ("ids",),
    "ready.parent": ("parent", "limit"),
    "dep.remove": ("issue", "depends_on", "actor"),
    "export.rows": (),
}

#: ``(argv, cwd) -> (code, stdout, stderr)`` for :data:`CLI_OPERATIONS`.
#: ``None`` forks the real binary; a test sets a fake here.
CLI_RUNNER = None

#: The query keys a GET on an issue PATH (``{id}`` in the template) may carry.
#:
#: Everything besides the id used to be dropped on such a GET, which kept the
#: read/write gate's boundary trivially true and also lost
#: ``include_dependents`` (the only way bd serve answers an issue's dependents).
#: Opening the query string wholesale would let any key a caller names reach
#: bd on a read, so it is opened by NAME, per operation, and any other key is
#: refused -- loudly, by :func:`_compose`, before a socket is opened.
GET_PATH_QUERY = {
    "get": frozenset({"include_dependents"}),
}

#: The operations above that WRITE. The gate is split on this, and so is
#: actor stamping: everything here changes the board and must be attributable.
#:
#: EACH WRITE'S BODY SHAPE IS ITS OWN. This table maps a name to a route and
#: stops there -- it does not reshape a caller's payload -- so whoever calls
#: a write has to send what ``bd serve`` declares, and the sets are not
#: similar to each other. Measured against a live bd 1.3.4 by sending one
#: unknown member (bd answers ``unknown_parameter`` and lists the accepted
#: set in ``detail``):
#:
#:   create      26 members, including ``id``
#:   update      actor, expected_assignee, expected_status, expected_version,
#:               force_assignee_transfer, force_close_policy, patch
#:   close       actor, reason, session, force, expected_version
#:   comment.add author, text
#:   dep.add     actor, edges[] -- and an edge is issue_id, depends_on_id,
#:               type, NOT a flat issue/depends_on pair
#:
#: ``dep.add`` is the one a reasonable guess gets wrong: the flat
#: ``{"issue": ..., "depends_on": ...}`` shape is a 400, so the edges array
#: is the shape to send. A fake server that answers any body with 200 will
#: not tell you -- ``tests/test_peer_beads_relay.py`` pins the sets so that
#: a wrong shape fails here rather than at a customer's board.
WRITE_OPERATIONS = frozenset({
    "create", "update", "close", "comment.add", "dep.add",
    # answered by the host's CLI (CLI_OPERATIONS), not by a bd serve route
    "dep.remove",
})

#: Where each write carries the actor.
#:
#: ``comment.add`` is the odd one and the reason this is a table: its request
#: body is ``AddCommentRequest{author, text}`` upstream, so stamping ``actor``
#: there would be an UNKNOWN MEMBER -- bd decodes create/update/close/comment
#: bodies as raw members and refuses anything not in the schema BY NAME (see
#: `createRequestMembers` in upstream create.go). A write that 400s is at
#: least visible; the failure this table prevents is a comment that lands with
#: nobody's name on it.
#:
#: ``update`` adds ``actor`` at the TOP level, beside a ``patch`` object --
#: the fields being edited live under ``patch``, the attribution does not.
ACTOR_FIELD = {
    "create": "actor",
    "update": "actor",
    "close": "actor",
    "comment.add": "author",
    "dep.add": "actor",
    # a CLI write: BoardRoute._cli moves it into the argv as ``--actor``
    "dep.remove": "actor",
}


def is_write(operation: str) -> bool:
    """Whether ``operation`` changes the board (and so needs the write gate)."""
    return operation in WRITE_OPERATIONS


def _with_actor(operation: str, payload: dict, actor: Optional[str]) -> dict:
    """``payload`` with the caller's ``actor`` stamped where bd reads it.

    The caller's own value is OVERWRITTEN, never merged with: the point of
    stamping is that the attribution is the machine this daemon admitted the
    call from (``mesh.peer_beads_accept``'s ``machine``), not a string the
    caller chose. A caller that could name itself could attribute its writes
    to another machine, which is worse than no attribution at all.

    ``None`` stamps nothing, and that is for the local caller -- a write this
    daemon makes on its own behalf has no peer to name.
    """
    if actor is None or not is_write(operation):
        return payload
    field = ACTOR_FIELD.get(operation, "actor")
    return {**payload, field: actor}


@dataclass(frozen=True)
class BoardRoute:
    """One named board, as this host configured it."""

    board: str
    db: str

    @property
    def workspace(self) -> Path:
        """The directory ``bd serve`` runs against.

        ``bd serve`` is given a WORKSPACE (a directory holding ``.beads``),
        not a ``.db`` file, and this registry stores the database path --
        ``br``'s unit. Two levels up from the file is that workspace. It is
        recorded here because step 4's CLI relay will need it; this module
        itself talks HTTP to a server started against it.
        """
        return Path(self.db).parent.parent

    def request(self, operation: str, payload: Optional[dict] = None,
                actor: Optional[str] = None) -> dict:
        """One tracker operation, answered by ``bd serve``.

        Blocking (``urllib``): callers on the event loop hand this to a
        thread -- see :func:`call`.

        ``actor`` is the machine this daemon admitted the call from. On a
        WRITE it is stamped into the body where bd reads it (:func:`_with_actor`),
        so the board's history says which machine made the change rather than
        which string the caller chose to send.
        """
        # The whitelist runs before a socket is opened: a refused operation
        # must not reach the tracker at all, or the refusal is only a claim
        # about our own code path while bd's token is what actually decides.
        refused = cli_beads.call_policy_operation_reason(operation)
        if refused is not None:
            raise RelayError("refused", f"{operation}: {refused}")
        # One place stamps the actor for every write, the CLI-answered ones
        # included (dep.remove): a read comes back unchanged.
        stamped = _with_actor(operation, payload or {}, actor)
        if operation in CLI_OPERATIONS:
            return self._cli(operation, stamped)
        return self._send(operation, stamped)

    def _cli(self, operation: str, payload: dict) -> dict:
        """One :data:`CLI_OPERATIONS` call, run by this host's ``bd``.

        The argv is fixed here: the caller names issue ids and nothing else.
        Any other key is refused rather than dropped, for the same reason
        :func:`_compose` refuses a stray query key -- a field the caller
        believes was carried and was not is a narrower call than the one it
        asked for.
        """
        allowed = CLI_KEYS[operation]
        stray = sorted(k for k in payload if k not in allowed)
        if stray:
            raise RelayError(
                "refused",
                f"{operation} carries no key {', '.join(stray)} "
                f"(it carries: {', '.join(allowed)})",
            )
        if operation == "export.rows":
            return self._export_rows()
        words = self._cli_words(operation, payload)
        argv = [cli_beads.BINARY, "--db", self.db, *words, "--json"]
        shown = words[2:] if words[:1] == ["--actor"] else words
        verb = " ".join(shown[:2])
        runner = CLI_RUNNER or _run_cli
        try:
            code, out, err = runner(argv, str(self.workspace))
        except (OSError, subprocess.SubprocessError) as exc:
            raise RelayError("unreachable", f"bd {verb}: {exc}") from None
        if code != 0:
            said = strip_wire((err or out or "").strip())[:300]
            raise RelayError("refused", f"bd {verb} answered {code}: {said}")
        text = (out or "").strip()
        if not text:
            return {} if operation == "dep.remove" else {"items": []}
        try:
            doc = json.loads(text)
        except ValueError:
            raise RelayError("unreachable", f"bd {verb} answered non-JSON") from None
        if operation == "dep.remove":
            return doc if isinstance(doc, dict) else {"result": doc}
        rows = doc if isinstance(doc, list) else (
            doc.get("comments") or doc.get("items") or doc.get("issues") or []
            if isinstance(doc, dict) else [])
        return {"items": [r for r in rows if isinstance(r, dict)]}

    def _export_rows(self) -> dict:
        """``export.rows``: the whole board as one file, carried in the answer.

        The argv is the one ``milestone.CliBoard.export_rows`` runs locally
        (``export -o <file> --json``), the file is this host's own
        temporary one, and the answer is :func:`file_carry.pack` of it."""
        argv = [cli_beads.BINARY, "--db", self.db, "export", "-o", file_carry.OUT,
                "--json"]
        runner = CLI_RUNNER or _run_cli
        try:
            code, out, err, data = file_carry.produce(argv, str(self.workspace), runner)
        except file_carry.CarryError as exc:
            raise RelayError("refused", f"bd export: {exc}") from None
        except (OSError, subprocess.SubprocessError) as exc:
            raise RelayError("unreachable", f"bd export: {exc}") from None
        if code != 0:
            said = strip_wire((err or out or "").strip())[:300]
            raise RelayError("refused", f"bd export answered {code}: {said}")
        if not data.strip():
            raise RelayError("refused", "bd export wrote no rows")
        return file_carry.pack(data)

    @staticmethod
    def _cli_words(operation: str, payload: dict) -> list:
        """The fixed argv after ``bd --db <db>`` for one CLI operation."""
        def one(key: str) -> str:
            value = payload.get(key)
            value = value.strip() if isinstance(value, str) else ""
            if not value or value.startswith("-"):
                # An id that starts with a dash would reach bd as a flag.
                raise RelayError("refused", f"{operation} needs an issue {key!r}")
            return value

        if operation == "comments.list":
            return ["comments", one("id")]
        if operation == "ready.parent":
            # milestone.ready_args, word for word (pinned by a test). Every
            # row (claunch-thulc): ``limit`` is 0 or absent -- the argv carries
            # ``--limit 0`` either way, and any other value is refused rather
            # than cut.
            if payload.get("limit", 0) != 0 or isinstance(payload.get("limit"), bool):
                raise RelayError("refused", "ready.parent takes limit 0 (every row) only")
            return ["ready", "--parent", one("parent"), "--unassigned",
                    "--type", "task", "--sort", "priority", "--limit", "0"]
        if operation == "dep.remove":
            actor = payload.get("actor")
            lead = ["--actor", str(actor)] if actor else []
            return [*lead, "dep", "remove", one("issue"), one("depends_on")]
        # show.many
        ids = payload.get("ids")
        if not isinstance(ids, list) or not ids:
            raise RelayError("refused", "show.many needs a non-empty 'ids' list")
        folded: list = []
        for raw in ids:
            issue = raw.strip() if isinstance(raw, str) else ""
            if not issue or issue.startswith("-"):
                raise RelayError("refused", f"show.many: {raw!r} is not an issue id")
            if issue not in folded:
                folded.append(issue)
        if len(folded) > SHOW_MANY_MAX:
            raise RelayError(
                "refused",
                f"show.many carries at most {SHOW_MANY_MAX} ids ({len(folded)} given)",
            )
        return ["show", *folded, *SHOW_MANY_FLAGS]

    def ready(self) -> bool:
        """Whether the board is actually readable right now."""
        try:
            self._send("ready", {"limit": 1})
        except RelayError:
            return False
        return True

    def _send(self, operation: str, payload: dict) -> dict:
        if operation == "ready":
            # A probe of a serve the idle clock stopped answers "ready": the
            # serve is servable and starts on the next real call. Waking it
            # for a probe would defeat the idle stop.
            idle = SERVE_IDLE_HOOK
            if idle is not None:
                try:
                    if idle(self.board):
                        return {}
                except Exception:  # noqa: BLE001 -- the probe still dials
                    log.exception("beads relay: the serve-idle hook failed for %s",
                                  self.board)
        else:
            # A real call marks the board's serve as in use.
            used = SERVE_USED_HOOK
            if used is not None:
                try:
                    used(self.board)
                except Exception:  # noqa: BLE001 -- the call still goes out
                    log.exception("beads relay: the serve-use hook failed for %s",
                                  self.board)
        # ``_compose`` returns the body, not just the route: it is the thing
        # that takes ``id`` out of the payload for the path, so the body it
        # hands back is the one to write. Serializing ``payload`` here instead
        # would put the id back in -- ``CreateIssueRequest`` has an ``id``
        # member, and ``AddCommentRequest`` refuses every member it does not
        # declare, so the caller would get bd's 400 for a key this module
        # itself had already decided not to send.
        method, path, body = _compose(operation, payload)
        host, port = serve_addr(self.board)
        if ":" in host and not host.startswith("["):
            # An IPv6 literal from the stored URL; the env spelling already
            # carries its brackets.
            host = f"[{host}]"
        url = f"http://{host}:{port}{path}"
        data = None
        headers = {
            # bd's DNS-rebinding check accepts loopback spellings and the bind
            # address only, and the relay bridge passes Host through.
            "Host": f"{LOOPBACK_HOST}:{port}",
            "Accept": "application/json",
        }
        if method != "GET":
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        token = token_value()
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=CALL_TIMEOUT) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = _error_detail(exc)
            if exc.code == 401:
                raise RelayError("unauthorized", detail) from None
            if exc.code == 404:
                # bd serve answers 404 ``not_found`` for an unknown ROUTE and
                # for an unknown ISSUE alike; only the detail tells them
                # apart (claunch-gjox8). Reporting a missing issue as a
                # missing route sent operators to check a board route that
                # was fine.
                if ISSUE_NOT_FOUND_DETAIL in detail:
                    raise RelayError("not_found", detail) from None
                raise RelayError("no_route", detail) from None
            if exc.code == 503:
                raise RelayError("not_ready", detail) from None
            raise RelayError("refused", detail) from None
        except (urllib.error.URLError, OSError) as exc:
            if _timed_out(exc):
                self._serve_timed_out()
            raise RelayError("unreachable", str(exc)) from None
        if not raw:
            return {}
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise RelayError(
                "unreachable", f"bd serve answered non-JSON for {operation}"
            ) from None
        return doc if isinstance(doc, dict) else {"items": doc}


    def _serve_timed_out(self) -> None:
        """Hand this board's serve to :data:`SERVE_TIMEOUT_HOOK`, if one is set.

        Only a STORED address is handed on: that is the serve the daemon
        started and can restart, and the URL its recovery compares against
        its own record (a different one is answered ``stale``). The env and
        default fallback name a serve no manager here owns.

        Every timeout reports; spacing restarts apart (and refusing one while
        another runs) is :meth:`ServeManager.recover_wedged`'s rule, kept in
        that one place.
        """
        hook = SERVE_TIMEOUT_HOOK
        if hook is None:
            return
        url = beads_db.bd_serve_url(self.board)
        if not url:
            return
        try:
            hook(self, url.strip())
        except Exception:  # noqa: BLE001 -- the caller's error stays the relay's
            log.exception("beads relay: the stuck-serve hook failed for %s",
                          self.board)


def _timed_out(exc: BaseException) -> bool:
    """Whether a urllib failure was the socket timing out.

    Two shapes reach :meth:`BoardRoute._send`: a timeout while connecting or
    sending arrives wrapped (``URLError(reason=timeout)``), and one while
    reading the answer -- a serve that accepted and never wrote, the live
    shape on shelter-zero-2 (claunch-dbrdd) -- arrives bare from
    ``resp.read()``.
    """
    cause = getattr(exc, "reason", exc)
    return isinstance(cause, (TimeoutError, socket.timeout))


def _run_cli(argv: list, cwd: str) -> tuple:
    """Fork ``argv`` in ``cwd`` with :data:`CALL_TIMEOUT`; ``(code, out, err)``.

    UTF-8 explicitly: the locale codec on some hosts (cp949) kills the read
    on the first Korean byte (claunch-gds6-subprocess-decode-cp949-ja5ih).
    """
    proc = subprocess.run(
        argv, cwd=cwd, check=False, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=CALL_TIMEOUT,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _compose(operation: str, payload: dict) -> tuple:
    """``(method, path, body)`` for one named operation, or a refusal.

    ``body`` is what ``_send`` writes on a non-GET request, and returning it
    from HERE is the point: a ``{id}`` in the template takes the path, so this
    function is the place that removes it from the body. A caller that
    serialized its own ``payload`` instead would put the id back --
    ``CreateIssueRequest`` has an ``id`` member, and ``AddCommentRequest``
    refuses every member it does not declare.

    A GET takes its arguments in the query string and carries no body.
    """
    entry = OPERATIONS.get(operation)
    if entry is None:
        raise RelayError(
            "refused",
            f"the board relay does not carry the {operation!r} operation "
            f"(it carries: {', '.join(sorted(OPERATIONS))})",
        )
    method, template = entry
    body = dict(payload)
    if "{id}" in template:
        issue = str(body.pop("id", "") or "").strip()
        if not issue:
            raise RelayError("refused", f"{operation} needs an issue 'id'")
        # One path segment: an id is a name, and a slash inside it must not
        # reach another endpoint.
        template = template.replace("{id}", quote(issue, safe=""))
        if method == "GET":
            allowed = GET_PATH_QUERY.get(operation, frozenset())
            stray = sorted(k for k in body if k not in allowed)
            if stray:
                raise RelayError(
                    "refused",
                    f"{operation} carries no query key {', '.join(stray)} "
                    f"(it carries: {', '.join(sorted(allowed)) or 'none'})",
                )
            args = {
                k: (("true" if v else "false") if isinstance(v, bool) else v)
                for k, v in body.items() if v is not None
            }
            if args:
                return method, f"{template}?{urlencode(args)}", {}
            return method, template, {}
        # Everything the caller passed besides the id is the BODY, and
        # ``_send`` writes it -- a write's arguments never go in the query
        # string.
        return method, template, body
    if method == "GET":
        # A GET takes its arguments in the query string, so no free-form body
        # reaches bd on a read.
        args = {
            k: (("true" if v else "false") if isinstance(v, bool) else v)
            for k, v in payload.items() if v is not None
        }
        if args:
            return method, f"{template}?{urlencode(args)}", {}
    return method, template, body


def _error_detail(exc: "urllib.error.HTTPError") -> str:
    """bd's own words for a refusal, with any reason token cut out.

    ``bd serve`` echoes request payloads in some error bodies, so a string a
    caller sent can come back inside one. Left alone it would travel home
    inside :func:`wire_reason`'s message, and a daemon on the far side of an
    older hop -- one that sends no token of its own -- would read it as the
    reason. Nothing here is trusted: the token is a transport marker this
    code writes, and a body must not be able to write it.
    """
    try:
        raw = exc.read()
        doc = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError, OSError):
        return f"bd serve answered {exc.code}"
    if isinstance(doc, dict):
        detail = doc.get("detail") or doc.get("reason") or doc.get("title")
        if detail:
            said = strip_wire(str(detail))
            if said:
                return f"bd serve answered {exc.code}: {said}"
    return f"bd serve answered {exc.code}"


async def call(route: BoardRoute, operation: str,
               payload: Optional[dict] = None,
               actor: Optional[str] = None) -> dict:
    """``route.request`` off the event loop.

    The hop is a blocking socket read of up to :data:`CALL_TIMEOUT` seconds
    and the caller is a peer request the daemon must keep serving other work
    during, so it runs in a thread.

    ``actor`` rides through to :meth:`BoardRoute.request`, which stamps it on
    a write.

    A call the host answers through its ``bd serve`` (anything but a
    :data:`CLI_OPERATIONS` call and the ``ready`` probe) asks the host's
    on-demand hook to start the serve again first when the idle clock stopped
    it (claunch-k0cs6.1). A failed ensure is logged and the call goes out
    anyway, so the caller reads the relay's own reason.
    """
    if (operation not in CLI_OPERATIONS and operation != "ready"
            and cli_beads.call_policy_operation_reason(operation) is None):
        ensure = SERVE_ENSURE_HOOK
        if ensure is not None:
            try:
                await asyncio.to_thread(ensure, route)
            except Exception:  # noqa: BLE001 -- the call reports its own failure
                log.exception("beads relay: starting board %s's serve on demand "
                              "failed", route.board)
    return await asyncio.to_thread(route.request, operation, payload, actor)


def _workspace_board(name: str, doc: Optional[dict] = None) -> Optional[BoardRoute]:
    """The route for a board that is a REGISTERED WORKSPACE, or ``None``.

    The override registry (``beads_db.configured``) is not the whole answer:
    a workspace that never set ``beads.boards.<name>`` still has a board at
    its default path, and refusing those made the board host unable to hand
    out the one thing every other surface already shows
    (:func:`beads_db.listing` draws them, ``Board._group_by_root`` puts them
    on the fleet). Widening it here is step 2 of claunch-6hhbz.2, and it is
    only safe together with the ``allow_boards`` gate — without the gate this
    one line would put EVERY workspace board on every connected machine.

    A workspace the operator declared REMOTE is ``None`` all the same, and
    that refusal happens in :func:`_route_for_name` before either branch --
    see there for why it cannot be a branch here.
    """
    for ws in workspaces.list_all(doc):
        if ws.name == name:
            ref = beads_db.workspace_ref(ws, doc)
            return BoardRoute(board=ref.name, db=ref.db)
    return None


def _route_for_name(name: str, doc: Optional[dict] = None) -> Optional[BoardRoute]:
    """The route ``name`` resolves to on this host, gate aside.

    A REMOTE DECLARATION IS CHECKED FIRST and ends the question
    (claunch-jydvt ①). ``beads.remote.<name>`` says the board's files live
    on another machine, and this daemon must not answer for them from a path
    of its own: the operator declared the board hosted elsewhere, and the
    local ``<ws.path>/.beads/beads.db`` is the file the DECLARATION said to
    stop using. Measured before this guard: with ``set_remote('alpha',
    'wsl-host')`` in place, ``route_for('alpha')`` handed out
    ``<ws.path>/.beads/beads.db`` — a daemon claiming to hold a board that
    another machine holds.

    It has to be here rather than inside :func:`_workspace_board` because the
    ``beads.boards`` override branch below wins first: a workspace with both
    an override and a remote declaration resolved to the override's path and
    made the same wrong claim. And it has to be here rather than in
    :func:`beads_db.workspace_ref`, because that function answers a QUESTION
    THE HOST STILL ASKS about itself — ``listing`` draws the row and
    ``Board._group_by_root`` finds the directory a remote board draws under
    (clamon-6hhbz.2 defect 1). 'Which path is this board's' and 'what does
    the relay hand out' are two questions, and only the second one turns
    remote.

    Then: an override wins (that is the path the operator chose), then a
    registered workspace's default board. A name that is neither is not this
    host's board.
    """
    if not name:
        return None
    machine = beads_db.remote_host(name, doc)
    if machine:
        raise BoardRouteRemote(name, machine)
    db = beads_db.configured(name, doc)
    if db:
        return BoardRoute(board=name, db=db)
    return _workspace_board(name, doc)


def route_for(board: str, relay: Optional[str] = None,
              operation: Optional[str] = None) -> BoardRoute:
    """The route for ``board``, or :class:`BoardRouteUnknown`.

    The registry is read fresh: it is a setting the operator edits while the
    daemon runs, and a cached answer would keep serving a board that was
    pointed somewhere else or removed.

    A board this daemon declared REMOTE raises :class:`BoardRouteRemote`
    before the gate is even consulted — it is refused for every caller,
    permitted or not, because there is no local route to hand out
    (:func:`_route_for_name`).

    ``relay`` is the relay row the CALL arrived on, and the board must be in
    that row's ``allow_boards`` (``store.allow_boards``). ``None`` means the
    caller cannot tell which relay it is — the inbound ``/peer/beads`` route
    is in exactly that position, because a relay bridge delivers plain HTTP
    to this daemon's own port and carries no uplink identity — and then the
    union across every row decides (:func:`store.allowed_boards`). Both
    answers keep the contract's default: a row with no ``allow_boards`` hands
    out nothing, so the gate being unset closes the route.

    ``operation`` picks WHICH gate the board must be in. A write
    (:func:`is_write`) is checked against ``allow_writes`` instead, and that
    list is already intersected with ``allow_boards`` by the store
    (:data:`store.ALLOW_WRITES_KEY`), so a board that can be written can
    always be read -- the refusal here says which of the two was missing.

    ``None`` means "a read, or ask before composing": the read gate answers.
    That is the conservative default for a caller that has not said what it
    is about to do, and it is what every pre-existing call site meant.
    """
    name = str(board or "").strip()
    doc = store.load()
    route = _route_for_name(name, doc)
    if route is None:
        raise BoardRouteUnknown(name)
    writing = operation is not None and is_write(operation)
    if writing:
        permitted = (
            store.allow_writes(relay, doc) if relay is not None
            else store.allowed_writes(doc)
        )
    else:
        permitted = (
            store.allow_boards(relay, doc) if relay is not None
            else store.allowed_boards(doc)
        )
    if name not in permitted:
        raise BoardRouteNotAllowed(name, relay, operation=operation)
    return route


def routes(relay: Optional[str] = None, operation: Optional[str] = None) -> list:
    """Every board this host will answer for ``relay``, by name.

    ``relay`` is REQUIRED IN SPIRIT: the argument-less form means "the union
    across every configured row", which is what an inbound call that cannot
    name its relay uses. Leaving an argument-less overload that answers "every
    board" would keep exactly the door the gate exists to close, so this
    function has no such mode — ``None`` is the union of the GATES, not the
    absence of one.

    ``operation`` picks the gate, as in :func:`route_for`: a write lists the
    boards this host would accept that write for. The probe
    (``mesh.peer_beads_probe``) calls this with ``ready`` and gets the READ
    list, which is what it asks about.
    """
    doc = store.load()
    writing = operation is not None and is_write(operation)
    if writing:
        permitted = (
            store.allow_writes(relay, doc) if relay is not None
            else store.allowed_writes(doc)
        )
    else:
        permitted = (
            store.allow_boards(relay, doc) if relay is not None
            else store.allowed_boards(doc)
        )
    out = []
    for name in sorted(permitted):
        try:
            route = _route_for_name(name, doc)
        except BoardRouteRemote:
            # Gated in but DECLARED REMOTE: this daemon has no local route to
            # hand out, so the board is simply not in the list it serves.
            # Listing it would put a board on the probe's answer that every
            # call for would then refuse (claunch-jydvt ①).
            continue
        if route is not None:
            out.append(route)
    return out
