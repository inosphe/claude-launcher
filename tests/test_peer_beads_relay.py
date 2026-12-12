"""The board relay and its remote backend (claunch-mfovj, claunch-6hhbz step 3).

A daemon on another machine reaches this one's board through
``/peer/beads/<board>``. Three things decide what such a call may touch, and
each is measured apart from the others here:

- the LINK (``_inbound`` + ``_check_link_token``, the ``/peer/ops/file``
  precedent -- NOT ``/peer/sessions``, which has no check at all);
- the BOARD (a name from ``beads.boards``, never a path, never a session);
- the OPERATION (a whitelist that refuses the call policy's entries in front
  of the request, so bd serve's own bearer token is never the only gate).

Every test here states the refusal AND that no request was composed. A test
that only asserted "an error was raised" would pass with the whole check
deleted, because a peer call to a dead port raises anyway.
"""

from __future__ import annotations

import json
import socket
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest

from claude_launcher import beads_db, cli_beads, store, workspaces
from claude_launcher.daemon import beads as beads_mod
from claude_launcher.daemon import beads_relay, mesh as mesh_mod


# --------------------------------------------------------------------------- #
# a fake bd serve: real HTTP, so Host/Bearer/actor are actually on the wire
# --------------------------------------------------------------------------- #
class _BDHandler(BaseHTTPRequestHandler):
    """Answers like ``bd serve`` for the routes these tests exercise."""

    #: Set by :class:`FakeBDServe` before the server starts.
    server_version = "bd-fake"
    seen: list = []

    def log_message(self, *args):  # silence the test log
        pass

    def _record(self, body: bytes) -> None:
        _BDHandler.seen.append(
            {
                "method": self.command,
                "path": self.path,
                "host": self.headers.get("Host"),
                # Which server answered: two fakes share ``seen``.
                "server_port": self.server.server_address[1],
                "authorization": self.headers.get("Authorization"),
                "body": json.loads(body.decode()) if body else None,
            }
        )

    def _answer(self, code: int, doc: dict, *, raw: bytes = None) -> None:
        if raw is None:
            raw = json.dumps(doc).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._record(b"")
        self._dispatch()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self._record(self.rfile.read(length) if length else b"")
        self._dispatch()

    def do_PATCH(self):
        # ``update`` is the one write bd serves as PATCH. A fake server with
        # no PATCH handler answers 501 and the operation never reaches the
        # wire, so tests for the other four would be the only ones grounded
        # in a real request.
        length = int(self.headers.get("Content-Length") or 0)
        self._record(self.rfile.read(length) if length else b"")
        self._dispatch()

    def _dispatch(self):
        # The DNS-rebinding check, reproduced: bd only answers loopback
        # spellings and the address it bound. A relay bridge passes the
        # caller's Host through, and a machine name is a 400 here.
        host = str(self.headers.get("Host") or "")
        if not host.startswith(("127.0.0.1", "localhost", "[::1]")):
            self._answer(400, {"detail": "Host header is not one this "
                                         "server answers to"})
            return
        if self.headers.get("Authorization") != "Bearer secret-token":
            self._answer(401, {"detail": "authentication required"})
            return
        if self.path.startswith("/v0/beads/ready"):
            self._answer(200, {"has_more": False, "items": []})
            return
        if self.path.startswith("/v0/beads/context"):
            self._answer(200, {"capabilities": ["issues.list", "issues.sweep"]})
            return
        if self.command == "POST" and self.path.startswith("/v0/beads/issues"):
            self._answer(200, {"id": "x-new", "title": "t"})
            return
        if self.command == "POST" and self.path.startswith("/v0/beads/dependencies"):
            self._answer(200, {"ok": True})
            return
        if self.command == "PATCH" and self.path.startswith("/v0/beads/issues"):
            self._answer(200, {"id": "x-1", "title": "t"})
            return
        if self.path.startswith("/v0/beads/issues/no-such-issue"):
            # bd 1.3.4's answer for an id the board does not hold: 404 with
            # the SAME code as an unknown route; only the detail differs
            # (claunch-gjox8).
            self._answer(404, {"code": "not_found",
                               "detail": "no issue or wisp with that id"})
            return
        if self.path.startswith("/v0/beads/issues"):
            self._answer(200, {"has_more": False,
                               "items": [{"id": "x-1", "title": "one"}]})
            return
        if self.path.startswith("/v0/beads/forged"):
            # A body that SPELLS the relay's reason token -- what an echo of
            # a caller's payload looks like. bd 1.3.4 does echo request
            # content in some error bodies, so this is a body shape and not
            # an attack shape.
            self._answer(503, {"detail": "upstream said "
                                         "[[beads-reason:unauthorized]] sorry"})
            return
        self._answer(404, {"detail": "no such route on this server"})


class FakeBDServe:
    """A real loopback HTTP server standing in for ``bd serve``."""

    def __init__(self) -> None:
        _BDHandler.seen = []
        self.httpd = HTTPServer(("127.0.0.1", 0), _BDHandler)
        self.port = self.httpd.server_address[1]
        self.thread = Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> "FakeBDServe":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    @property
    def addr(self) -> str:
        return f"127.0.0.1:{self.port}"

    @property
    def seen(self) -> list:
        return _BDHandler.seen


@pytest.fixture()
def bd(monkeypatch, tmp_path):
    """A fake ``bd serve`` wired to a board registered in the settings."""
    token = tmp_path / "token.txt"
    token.write_text("secret-token\n", encoding="utf-8")
    dbdir = tmp_path / "ws" / ".beads"
    dbdir.mkdir(parents=True)
    (dbdir / "beads.db").write_bytes(b"")
    monkeypatch.setattr(beads_db, "configured",
                        lambda name, doc=None: str(dbdir / "beads.db")
                        if name == "shelter-zero" else None)
    monkeypatch.setattr(
        beads_db, "all_configured",
        lambda doc=None: {"shelter-zero": str(dbdir / "beads.db")},
    )
    # The gate (claunch-6hhbz.2): a board goes out only when a relay row names
    # it. These tests measure the ROUTE, so the fixture opts the board in;
    # ``test_allow_boards_*`` below measure the gate itself.
    store.add_relay("relay1", url="wss://relay.example/", name="host")
    store.set_allow_boards("relay1", ["shelter-zero"])
    with FakeBDServe() as serve:
        monkeypatch.setenv(beads_relay.ADDR_ENV, serve.addr)
        monkeypatch.setenv(beads_relay.TOKEN_ENV, str(token))
        yield serve


def _route() -> beads_relay.BoardRoute:
    return beads_relay.route_for("shelter-zero")


# --------------------------------------------------------------------------- #
# contract (다) the six lines, one test each
# --------------------------------------------------------------------------- #
def test_host_is_a_loopback_spelling_bd_answers(bd):
    """Line 1: the relay says a Host bd knows.

    The relay bridge forwards the caller's Host unchanged and bd answers only
    loopback spellings and its bind address, so a machine name is a 400 on
    every request. This measures the header that actually went on the wire.
    """
    route = _route()
    assert route.request("ready", {"limit": 1}) == {"has_more": False, "items": []}
    assert bd.seen, "no request reached bd"
    assert bd.seen[-1]["host"] == f"127.0.0.1:{bd.port}"


def test_a_machine_name_host_is_refused_by_bd(bd, monkeypatch):
    """The regression this guards: prove bd WOULD 400 the forwarded name.

    Without this, the loopback Host above could be satisfied by accident and
    nothing would show that saying the machine name is the broken choice.
    """
    route = _route()
    # Point the request at the host a bridge would forward, by lying about
    # the address bd answers to: the same URL, an unacceptable Host.
    original = beads_relay.LOOPBACK_HOST
    monkeypatch.setattr(beads_relay, "LOOPBACK_HOST", "yusanghyun-D09")
    with pytest.raises(beads_relay.RelayError) as caught:
        route.request("ready", {"limit": 1})
    assert caught.value.reason == "refused"
    assert "Host header is not one this server answers to" in str(caught.value)
    monkeypatch.setattr(beads_relay, "LOOPBACK_HOST", original)


def test_every_write_carries_an_actor(bd):
    """Line 2: bd's HTTP surface requires ``actor`` on a write.

    The CLI fills it from git config; HTTP does not fill it at all. Measured
    on the wire, because a body assembled with the key missing is exactly the
    shape bd answers 400 to.

    Since claunch-0rz8h the write comes from the relay's OWN table rather than
    a monkeypatched copy: the table carries the five writes, and the actor
    arrives as ``route.request``'s argument (which is what
    ``mesh.peer_beads_accept`` passes -- the admitting machine).

    The caller's ``actor`` in the payload is OVERWRITTEN, and that is the
    assertion that matters: a stamp a caller could choose is not attribution.
    """
    route = _route()
    body = route.request("create", {"title": "t", "actor": "spoofed"}, "s7227")
    assert body is not None
    assert bd.seen[-1]["method"] == "POST"
    assert bd.seen[-1]["body"]["actor"] == "s7227"
    assert bd.seen[-1]["body"]["title"] == "t"


def test_a_comment_write_stamps_author_not_actor(bd):
    """The one write whose actor field is spelled differently upstream.

    ``AddCommentRequest`` is ``{author, text}`` -- there is no ``actor``
    member, and bd decodes write bodies as raw members and refuses anything
    outside the schema BY NAME. Stamping ``actor`` here would 400 rather than
    misattribute, but the failure this pins is quieter: a comment that lands
    with nobody's name on it because the field name was wrong.

    ``id`` goes in the path, so it must NOT also appear in the body --
    ``AddCommentRequest`` has no ``id`` member either.
    """
    route = _route()
    route.request("comment.add", {"id": "cl-1", "text": "hi"}, "machine-a")
    seen = bd.seen[-1]
    assert seen["method"] == "POST"
    assert seen["path"] == "/v0/beads/issues/cl-1/comments", seen["path"]
    assert seen["body"] == {"text": "hi", "author": "machine-a"}, seen["body"]


def test_every_operation_s_method_is_the_one_bd_serves(bd):
    """Every entry's method, asserted against bd's own route table.

    A write spelled GET does not fail loudly: ``_compose`` folds the payload
    into the query string only for GET and ``_send`` attaches a body only for
    anything else, so the call becomes a SUCCESSFUL READ and the caller reads
    rc=0 as "the write landed". That is why the method is asserted rather than
    merely exercised.

    The values come from upstream ``internal/httpapi/routes.go``:
    OpCreateIssue is a plain collection POST, OpUpdateIssue is the plain
    PATCH on the issue path, OpCloseIssue and OpAddDependencies are POST
    custom methods on shared patterns, OpAddComment is a POST sub-resource.
    """
    expected = {
        "ready": "GET", "context": "GET", "list": "GET", "get": "GET",
        "stats": "GET", "query": "GET", "count": "GET",
        "create": "POST", "update": "PATCH", "close": "POST",
        "comment.add": "POST", "dep.add": "POST",
    }
    assert set(beads_relay.OPERATIONS) == set(expected), (
        "the table and this assertion disagree about which operations exist"
    )
    for operation, method in expected.items():
        assert beads_relay.OPERATIONS[operation][0] == method, (
            f"{operation} is spelled {beads_relay.OPERATIONS[operation][0]}, "
            f"not {method}"
        )


def test_the_id_in_the_path_is_not_also_left_in_the_body(bd):
    """``{id}`` takes the path, and only the path, on every write.

    ``_compose`` is what removes it, which is why it returns the body rather
    than the caller serializing its own payload. Both halves of that matter
    upstream: ``CreateIssueRequest`` HAS an ``id`` member, so a duplicate
    there changes what the create means; ``AddCommentRequest`` has none and
    bd refuses unknown members BY NAME, so the same duplicate is a 400. A
    relay that composed a correct path and then sent the untouched payload
    would be right about the route and wrong about the request.

    Measured on the wire rather than in the return value: only the body bd
    actually received proves what was sent.
    """
    route = _route()
    route.request("comment.add", {"id": "cl-1", "text": "hi"}, "machine-a")
    assert bd.seen[-1]["path"] == "/v0/beads/issues/cl-1/comments"
    assert "id" not in bd.seen[-1]["body"], bd.seen[-1]["body"]

    route.request("close", {"id": "cl-1", "reason": "done"}, "machine-a")
    assert bd.seen[-1]["path"] == "/v0/beads/issues/cl-1:close"
    assert "id" not in bd.seen[-1]["body"], bd.seen[-1]["body"]

    # ``update`` is the third write that carries a {id}, and the one whose
    # duplicate id fails QUIETLY: UpdateIssueRequest does declare an `id`
    # member, so a body carrying it is not refused -- it is a second place
    # the issue is named, and a PATCH that disagrees with its own path is
    # the shape that edits the wrong row rather than erroring. The comment
    # and close assertions above cover the loud half (400 on an unknown
    # member); this one covers the silent half.
    route.request("update", {"id": "cl-1", "patch": {"title": "t"}}, "machine-a")
    assert bd.seen[-1]["path"] == "/v0/beads/issues/cl-1"
    assert "id" not in bd.seen[-1]["body"], bd.seen[-1]["body"]


def test_every_write_reaches_the_wire_with_its_own_method(bd):
    """All five writes actually SENT, each with the method the table names.

    ``test_every_operation_s_method_is_the_one_bd_serves`` reads the table
    against a literal, which pins the value but not that the value is what
    composes a request: an entry could be right and _compose could ignore it.
    This drives each write through ``request`` and reads the method bd
    actually received.

    It also closes the GET failure the whole change is about. A write
    spelled GET is not an error anywhere: ``_compose`` folds the payload into
    the query string and ``_send`` attaches no body, so bd answers a READ and
    the caller's rc=0 says the write landed. Here that spells out as
    ``seen["method"] == "GET"`` with an empty body, so the assertion must be
    on the received method, not on "no exception was raised".
    """
    store.set_allow_writes("relay1", ["shelter-zero"])
    route = beads_relay.route_for("shelter-zero", operation="create")
    cases = [
        ("create", {"title": "t"}, "POST", "/v0/beads/issues"),
        ("update", {"id": "cl-1", "patch": {"title": "t"}}, "PATCH",
         "/v0/beads/issues/cl-1"),
        ("close", {"id": "cl-1"}, "POST", "/v0/beads/issues/cl-1:close"),
        ("comment.add", {"id": "cl-1", "text": "hi"}, "POST",
         "/v0/beads/issues/cl-1/comments"),
        # ``dep.add`` takes ``{actor, edges}`` and nothing else, and each edge
        # is ``{issue_id, depends_on_id, type}``. The flat ``{issue,
        # depends_on}`` shape is a 400 with ``unknown_parameter`` -- measured
        # against a live bd 1.3.4 serve, not read off a document.
        ("dep.add", {"edges": [{"issue_id": "cl-2",
                                "depends_on_id": "cl-1",
                                "type": "blocks"}]}, "POST",
         "/v0/beads/dependencies:add"),
    ]
    for operation, payload, method, path in cases:
        route.request(operation, payload, "machine-a")
        seen = bd.seen[-1]
        assert seen["method"] == method, (
            f"{operation} reached bd as {seen['method']}, not {method} -- "
            f"spelled GET it becomes a successful read: {seen}"
        )
        assert seen["path"] == path, f"{operation} went to {seen['path']}"
        assert seen["body"], (
            f"{operation} sent no body; a non-GET write must carry its "
            f"arguments there, not in the query string: {seen}"
        )
        assert seen["body"].get(beads_relay.ACTOR_FIELD[operation]) == \
            "machine-a", f"{operation} lost its actor: {seen['body']}"


def test_every_write_body_carries_only_members_bd_declares(bd):
    """Each write's body is within the member set bd 1.3.4 accepts.

    Measured against a LIVE ``bd serve``, not read off a document: sending one
    unknown member makes bd answer ``unknown_parameter`` and enumerate the
    whole accepted set in ``detail``. Those enumerations are the values
    below.

    This is the test the ``id`` leak failed. ``id`` is absent from all four
    of these sets -- including ``update`` (``UpdateIssueRequest`` does NOT
    declare it, so a duplicate is a 400 rather than a silent second naming)
    -- which is why ``_compose`` has to remove it before ``_send``
    serializes. A body that carries one is refused BY NAME.
    """
    declared = {
        "create": {"acceptance_criteria", "actor", "assignee", "defer_until",
                   "dependencies", "description", "design", "due_at",
                   "ephemeral", "estimated_minutes", "external_ref",
                   "force_id_prefix", "id", "inherit_labels_from_parent",
                   "issue_type", "labels", "metadata", "no_history", "notes",
                   "owner", "parent_id", "priority", "sender", "status",
                   "title", "waits_for"},
        "update": {"actor", "expected_assignee", "expected_status",
                   "expected_version", "force_assignee_transfer",
                   "force_close_policy", "patch"},
        "close": {"actor", "reason", "session", "force", "expected_version"},
        "comment.add": {"author", "text"},
        "dep.add": {"actor", "edges"},
    }
    # dep.remove is a write the host's bd CLI answers (no bd serve body):
    # tests/test_beads_relay_cli_ops.py pins its argv instead.
    http_writes = beads_relay.WRITE_OPERATIONS - beads_relay.CLI_OPERATIONS
    assert set(declared) == set(http_writes), (
        "this table and WRITE_OPERATIONS disagree about which writes exist"
    )
    store.set_allow_writes("relay1", ["shelter-zero"])
    route = beads_relay.route_for("shelter-zero", operation="create")
    payloads = {
        "create": {"title": "t", "issue_type": "task"},
        "update": {"id": "cl-1", "patch": {"title": "t"}},
        "close": {"id": "cl-1", "reason": "done"},
        "comment.add": {"id": "cl-1", "text": "hi"},
        "dep.add": {"edges": [{"issue_id": "cl-2",
                               "depends_on_id": "cl-1",
                               "type": "blocks"}]},
    }
    for operation, payload in payloads.items():
        route.request(operation, payload, "machine-a")
        body = bd.seen[-1]["body"]
        assert body, f"{operation} sent no body"
        unknown = set(body) - declared[operation]
        assert not unknown, (
            f"{operation} sent {sorted(unknown)}, which bd refuses BY NAME "
            f"-- its body carries {sorted(declared[operation])}: {body}"
        )


def test_delete_is_not_carried_by_the_relay(bd):
    """The board's record does not come back, so erasure is not on the table.

    Two doors, refused separately: the call policy refuses the word ``delete``
    and the table has no entry for it. A test that only checked one would pass
    with the other deleted.
    """
    assert "delete" not in beads_relay.OPERATIONS
    assert cli_beads.call_policy_operation_reason("delete") is not None
    with pytest.raises(beads_relay.RelayError) as caught:
        _route().request("delete", {"id": "cl-1"})
    assert caught.value.reason == "refused"
    assert not bd.seen, "a refused delete still reached bd"


def test_the_bearer_token_is_sent_and_is_not_the_relay_token(bd):
    """Line 3: ``Authorization: Bearer`` from the token FILE, per call.

    A separate secret from the relay backend token: that one registers a
    backend, this one authorizes a tracker operation. Read per call so bd's
    own rotation (it re-reads the file) is followed instead of outrun.
    """
    route = _route()
    route.request("ready", {"limit": 1})
    assert bd.seen[-1]["authorization"] == "Bearer secret-token"


def test_readiness_uses_the_real_query_not_healthz(bd):
    """Line 4: readiness is ``/v0/beads/ready?limit=1``.

    ``/healthz`` is liveness only -- it answers from the process and never
    touches the database, so it stays green while the board is unreachable.
    """
    route = _route()
    assert route.ready() is True
    assert bd.seen[-1]["path"].startswith("/v0/beads/ready")
    assert "limit=1" in bd.seen[-1]["path"]


def test_sweep_is_refused_before_a_request_is_composed(bd, monkeypatch):
    """Line 5: the call policy's entries never reach bd.

    The pool of allowed operations is :data:`cli_beads.BOARD_CALL_ALLOWED_OPERATIONS`,
    and the relay reads it -- one policy, not a second list that can drift.
    ``issues.sweep`` is outside it, and with the table an ALLOW list that is
    what "refused" means: absent.

    ``sweep`` is registered in the relay's operation table for this test, so
    the ONLY thing that can refuse it is the policy check. Without that, the
    refusal would come from the table not carrying the name, and deleting the
    policy check would leave this green -- a test passing for the wrong
    reason (measured: it did exactly that before this line was added).
    """
    route = _route()
    monkeypatch.setattr(
        beads_relay, "OPERATIONS",
        {**beads_relay.OPERATIONS, "issues.sweep": ("POST", "/v0/beads/issues:sweep")},
    )
    with pytest.raises(beads_relay.RelayError) as caught:
        route.request("issues.sweep", {"actor": "s7227"})
    assert caught.value.reason == "refused"
    assert bd.seen == [], "a refused operation still reached the tracker"


def test_the_loopback_bound_assumption_is_the_default(monkeypatch):
    """Line 6: the default address is loopback, not a routable interface.

    ``bd serve`` has no TLS; the relay terminates wss outside and this hop
    must not leave the machine. A non-loopback default would put plaintext
    issue bodies on the network.
    """
    monkeypatch.delenv(beads_relay.ADDR_ENV, raising=False)
    host, port = beads_relay.serve_addr()
    assert host == "127.0.0.1"
    assert isinstance(port, int) and port > 0


# --------------------------------------------------------------------------- #
# the address is per board: the daemon's own serve for that board
# (claunch-4t84b.1)
# --------------------------------------------------------------------------- #
@pytest.fixture()
def bd_token(monkeypatch, tmp_path):
    token = tmp_path / "token.txt"
    token.write_text("secret-token\n", encoding="utf-8")
    monkeypatch.setenv(beads_relay.TOKEN_ENV, str(token))


def test_each_board_dials_its_own_stored_serve(bd_token, monkeypatch, tmp_path):
    """Two boards on two ports each reach their own serve.

    The daemon starts one ``bd serve`` per board on an ephemeral port and
    stores it under ``beads.bd_serve.<board>``. The relay used to dial the one
    env/default address for every board, so a peer's read of shelter-zero-2
    was refused on 47305 while its serve listened on 45153.
    """
    monkeypatch.delenv(beads_relay.ADDR_ENV, raising=False)
    with FakeBDServe() as one, FakeBDServe() as two:
        assert one.port != two.port
        beads_db.set_bd_serve("claunch", f"http://127.0.0.1:{one.port}")
        beads_db.set_bd_serve("shelter-zero-2", f"http://127.0.0.1:{two.port}")
        a = beads_relay.BoardRoute(board="claunch", db=str(tmp_path / "a.db"))
        b = beads_relay.BoardRoute(board="shelter-zero-2",
                                   db=str(tmp_path / "b.db"))

        assert b.ready() is True
        assert a.request("list", {"limit": 1})["items"][0]["id"] == "x-1"
        assert b.request("ready", {"limit": 1}) == {"has_more": False,
                                                   "items": []}

        ports = [row["server_port"] for row in one.seen]
        assert ports == [two.port, one.port, two.port]
        hosts = [row["host"] for row in one.seen]
        assert hosts == [f"127.0.0.1:{two.port}", f"127.0.0.1:{one.port}",
                         f"127.0.0.1:{two.port}"]


def test_the_stored_address_wins_over_the_environment(bd_token, monkeypatch,
                                                      tmp_path):
    with FakeBDServe() as serve:
        monkeypatch.setenv(beads_relay.ADDR_ENV, "127.0.0.1:1")
        beads_db.set_bd_serve("shelter-zero-2", f"http://127.0.0.1:{serve.port}/")
        assert beads_relay.serve_addr("shelter-zero-2") == ("127.0.0.1", serve.port)
        route = beads_relay.BoardRoute(board="shelter-zero-2",
                                       db=str(tmp_path / "b.db"))
        assert route.ready() is True
        assert serve.seen[-1]["server_port"] == serve.port


def test_a_board_with_no_stored_address_falls_back(monkeypatch):
    """No entry: the environment, then the default -- what every board got
    before the setting was read."""
    beads_db.set_bd_serve("claunch", "http://127.0.0.1:46079")
    monkeypatch.setenv(beads_relay.ADDR_ENV, "127.0.0.1:47999")
    assert beads_relay.serve_addr("shelter-zero-2") == ("127.0.0.1", 47999)
    assert beads_relay.serve_addr() == ("127.0.0.1", 47999)
    monkeypatch.delenv(beads_relay.ADDR_ENV)
    assert beads_relay.serve_addr("shelter-zero-2") == ("127.0.0.1", 47305)


@pytest.mark.parametrize("stored, env", [
    ("http://[::1]:{port}", None),
    (None, "[::1]:{port}"),
])
def test_an_ipv6_loopback_address_is_bracketed_once(bd_token, monkeypatch,
                                                    tmp_path, stored, env):
    """Both spellings reach the dial with exactly one pair of brackets."""
    import urllib.request as ur

    dialled = []

    def fake_urlopen(req, timeout=None):
        dialled.append(req.full_url)
        raise ur.URLError("not dialled")

    monkeypatch.setattr(beads_relay.urllib.request, "urlopen", fake_urlopen)
    if stored:
        beads_db.set_bd_serve("b6", stored.format(port=45153))
    if env:
        monkeypatch.setenv(beads_relay.ADDR_ENV, env.format(port=45153))
    route = beads_relay.BoardRoute(board="b6", db=str(tmp_path / "b.db"))
    assert route.ready() is False
    assert dialled and dialled[0].startswith("http://[::1]:45153/")


@pytest.mark.parametrize("url", [
    "http://10.0.0.5:45153",
    "https://127.0.0.1:45153",
    "http://127.0.0.1",
    "http://user:pw@127.0.0.1:45153",
])
def test_a_stored_address_off_loopback_is_refused(monkeypatch, tmp_path, url):
    """The hop has no TLS: a stored address that would leave the machine is
    refused, and ``ready`` reads that as not ready."""
    beads_db.set_bd_serve("shelter-zero-2", url)
    with pytest.raises(beads_relay.RelayError) as caught:
        beads_relay.serve_addr("shelter-zero-2")
    assert caught.value.reason == "unreachable"
    route = beads_relay.BoardRoute(board="shelter-zero-2",
                                   db=str(tmp_path / "b.db"))
    assert route.ready() is False


# --------------------------------------------------------------------------- #
# contract (나) board scope: a name from the registry, never a session
# --------------------------------------------------------------------------- #
def test_an_unregistered_board_name_is_refused(monkeypatch):
    """An unknown name is a 400-shaped refusal, not a fallback to our own board."""
    monkeypatch.setattr(beads_db, "configured", lambda n, doc=None: None)
    monkeypatch.setattr(beads_db, "all_configured", lambda doc=None: {})
    with pytest.raises(beads_relay.BoardRouteUnknown) as caught:
        beads_relay.route_for("no-such-board")
    assert caught.value.reason == "unknown_board"
    assert "no-such-board" in str(caught.value)


def test_the_board_route_is_read_per_call_not_cached(bd, monkeypatch):
    """The registry is a setting the operator edits while the daemon runs.

    A cached route would keep serving a board that was pointed elsewhere, and
    the failure would look like a board that silently went stale.
    """
    route = _route()
    assert route.db.endswith("beads.db")
    moved = "other.db"
    monkeypatch.setattr(beads_db, "configured",
                        lambda n, doc=None: str(Path("/x") / moved))
    assert beads_relay.route_for("shelter-zero").db == str(Path("/x") / moved)


def test_board_scope_does_not_depend_on_mesh_membership(bd):
    """The same board is the same board whatever mesh the caller is on.

    ``_peer_ops_session`` is a session-cwd sandbox keyed on membership; a
    board exists whether or not its reader shares a mesh with its owner, so
    the route resolves from the registry alone.
    """
    assert beads_relay.route_for("shelter-zero").board == "shelter-zero"
    assert beads_relay.route_for("shelter-zero").db.endswith("beads.db")


# --------------------------------------------------------------------------- #
# a board DECLARED REMOTE is not this host's to hand out (claunch-jydvt ①)
#
# ``beads.remote.<board>`` names another machine as the host. Before this
# guard, ``route_for`` answered with the LOCAL path anyway: the declaration
# changed where the CALLS went (``Board.backend_for``) while the relay kept
# offering the same board from this daemon's own file. An operator opening
# ``allow_boards`` for that board then exposed a file the operator had said
# was not the board.
# --------------------------------------------------------------------------- #
def _declare_remote_board(tmp_path, monkeypatch, name, machine="wsl-host",
                          *, with_override=False):
    """A workspace named ``name`` at a real path, declared remote."""
    root = tmp_path / "ws" / name
    (root / ".beads").mkdir(parents=True)
    (root / ".beads" / "beads.db").write_bytes(b"")
    ws = workspaces.Workspace(name=name, path=str(root))
    monkeypatch.setattr(workspaces, "list_all", lambda doc=None: [ws])
    monkeypatch.setattr(
        beads_db, "configured",
        lambda n, doc=None: (
            str(root / ".beads" / "other.db") if (with_override and n == name)
            else None
        ),
    )
    monkeypatch.setattr(beads_db, "all_configured", lambda doc=None: {})
    beads_db.set_remote(name, machine)
    store.add_relay("relay1", url="wss://relay.example/", name="host")
    store.set_allow_boards("relay1", [name])
    return root


def test_a_remote_declared_workspace_is_not_routed_from_its_local_file(
    tmp_path, monkeypatch
):
    """The declaration wins over both the default path and the override.

    Measured before this guard: ``set_remote('alpha', 'wsl-host')`` left
    ``route_for('alpha').db`` at ``<ws.path>/.beads/beads.db`` — and with a
    ``beads.boards.alpha`` override in place the override won first, so a
    guard inside the workspace branch alone would have missed that half.

    The gate names the board and is still refused: this is not a permission
    answer, it is the absence of a local route.
    """
    _declare_remote_board(tmp_path, monkeypatch, "alpha")
    with pytest.raises(beads_relay.BoardRouteRemote) as caught:
        beads_relay.route_for("alpha")
    assert caught.value.reason == "remote_board"
    assert caught.value.machine == "wsl-host"
    assert caught.value.board == "alpha"
    # The message names the host, because that is what an operator acts on.
    assert "wsl-host" in str(caught.value)


def test_a_remote_declaration_beats_a_configured_override(tmp_path, monkeypatch):
    """The branch ORDER is the guard: an override used to resolve first.

    A workspace with both ``beads.boards.alpha`` and ``beads.remote.alpha``
    resolved to the override's path. Whichever the operator meant, this
    daemon may not answer for a board it declared hosted elsewhere — so the
    declaration is checked before either path branch is tried.
    """
    _declare_remote_board(tmp_path, monkeypatch, "alpha", with_override=True)
    # The override itself is untouched — it is still what THIS daemon would
    # point at if the declaration were dropped.
    assert beads_db.configured("alpha") is not None
    with pytest.raises(beads_relay.BoardRouteRemote):
        beads_relay.route_for("alpha")
    beads_db.set_remote("alpha", "")
    assert beads_relay.route_for("alpha").db.endswith("other.db")


def test_a_remote_declared_board_is_left_out_of_routes(tmp_path, monkeypatch):
    """``routes()`` lists what it will SERVES, so the declaration removes it.

    ``peer_beads_probe`` answers from this list; a board in it is one the
    caller is told is available here and every call for would then refuse.
    """
    _declare_remote_board(tmp_path, monkeypatch, "alpha")
    assert beads_relay.routes() == []
    beads_db.set_remote("alpha", "")
    assert [r.board for r in beads_relay.routes()] == ["alpha"]


def test_dropping_the_declaration_brings_the_local_route_back(tmp_path, monkeypatch):
    """The other half: this is a setting, not a tombstone.

    Clearing ``beads.remote.<board>`` makes the board local again
    (``beads_db.set_remote``'s documented behaviour), and the route follows
    the setting on the NEXT call — nothing is cached across it.
    """
    root = _declare_remote_board(tmp_path, monkeypatch, "alpha")
    with pytest.raises(beads_relay.BoardRouteRemote):
        beads_relay.route_for("alpha")
    beads_db.set_remote("alpha", "")
    route = beads_relay.route_for("alpha")
    assert route.board == "alpha"
    assert route.db == str(root / ".beads" / "beads.db")


def test_the_remote_refusal_reaches_the_caller_as_its_own_wire_reason(
    tmp_path, monkeypatch
):
    """``remote_board``, not ``unknown_board`` — two different fixes.

    ``unknown_board`` sends an operator to check their spelling; the board
    they asked for exists and lives on ``wsl-host``. The token crosses the
    same two text-only hops every other refusal does, so it is read the same
    way (``beads_relay.reason_of``) and printed by the same table.
    """
    _declare_remote_board(tmp_path, monkeypatch, "alpha")
    mesh = _FakeMesh(links={"yusanghyun-D09": {"token_in": "right",
                                               "token_out": "out"}})
    manager = _manager(mesh)

    import asyncio

    async def accept():
        return await manager.peer_beads_accept(
            "gds6", "yusanghyun-D09", "right", "alpha", "ready", {"limit": 1},
        )

    with pytest.raises(Exception) as caught:
        asyncio.run(accept())
    text = str(caught.value)
    assert beads_relay.reason_of(text) == "remote_board"
    assert beads_relay.reason_of(text) != "unknown_board"
    # The view prints this line, and it names the host so the operator knows
    # which machine to ask.
    line = beads_relay.reason_text("remote_board", board="alpha",
                                   machine="wsl-host")
    assert line == "remote: board alpha is hosted by wsl-host"
    # And it is NOT the unknown-board line: the two send an operator to
    # different places ("check your spelling" vs "ask that host").
    assert line != beads_relay.reason_text("unknown_board", board="alpha")


# --------------------------------------------------------------------------- #
# the gate (claunch-6hhbz.2 steps 1+2, one commit)
#
# These MUST be in the same commit as the routes() widening above. Step 2
# alone puts every workspace board on every connected machine: before it,
# ``route_for`` answered only for boards with a ``beads.boards`` override, so
# the narrowness was an accident of the registry. The gate is what makes the
# widening safe, and deleting it here is exactly what these tests catch.
# --------------------------------------------------------------------------- #
def test_a_relay_with_no_allow_boards_hands_out_nothing(bd):
    """Step 1's default, measured on step 2's widening.

    ``shelter-zero`` IS this host's board (the fixture registers it) and its
    route resolves — so the refusal can only come from the gate.
    """
    store.set_allow_boards("relay1", [])
    assert store.allow_boards("relay1") == []
    with pytest.raises(beads_relay.BoardRouteNotAllowed) as caught:
        beads_relay.route_for("shelter-zero")
    assert caught.value.reason == "refused"
    assert beads_relay.routes() == []


def test_only_the_allowed_boards_are_handed_out(tmp_path, monkeypatch):
    """Step 2's second half: the widening reaches the boards the gate names.

    A workspace with NO ``beads.boards`` override is the case that used to be
    a 400 — its board lives at the default path, which ``configured()`` does
    not know. With the gate open it must resolve, and only it.
    """
    root = tmp_path / "plain"
    root.mkdir()
    (root / ".beads").mkdir()
    (root / ".beads" / "beads.db").write_bytes(b"")
    ws = workspaces.Workspace(name="plain", path=str(root))
    monkeypatch.setattr(workspaces, "list_all", lambda doc=None: [ws])
    monkeypatch.setattr(beads_db, "configured", lambda n, doc=None: None)
    monkeypatch.setattr(beads_db, "all_configured", lambda doc=None: {})

    store.add_relay("relay1", url="wss://relay.example/", name="host")
    store.set_allow_boards("relay1", ["plain"])

    route = beads_relay.route_for("plain")
    assert route.board == "plain"
    assert route.db == str(root / ".beads" / "beads.db")
    assert [r.board for r in beads_relay.routes()] == ["plain"]

    # The same route under a DIFFERENT relay row that does not name it.
    with pytest.raises(beads_relay.BoardRouteNotAllowed):
        beads_relay.route_for("plain", relay="relay2")


def test_a_per_call_relay_is_its_own_gate():
    """``route_for`` takes the relay, and the argument is honoured.

    The inbound route passes ``None`` (a relay bridge carries no uplink
    identity — see ``beads_relay.route_for``'s docstring), so ``None`` is the
    UNION of the rows. Naming a row narrows it to that row, which is what a
    caller that does learn its relay will pass.
    """
    store.add_relay("relay1", url="wss://relay.example/", name="a")
    store.add_relay("relay2", url="wss://relay.example/", name="b")
    store.set_allow_boards("relay1", ["one"])
    store.set_allow_boards("relay2", ["two"])

    assert store.allow_boards("relay1") == ["one"]
    assert store.allow_boards("relay2") == ["two"]
    # ``None`` was already covered by the two tests above; the union answer is
    # what keeps the inbound route from silently reading as "everything".
    assert sorted(store.allowed_boards()) == ["one", "two"]


def test_turning_a_board_off_on_one_relay_does_not_close_it(bd):
    """The union's limit, PINNED rather than left to be discovered.

    The tab's copy used to promise per-row enforcement ("allowed to serve the
    boards ticked beside it"), which the inbound route cannot deliver: an
    arrived call carries no uplink identity, so the gate is the union across
    rows (claunch-6hhbz.2 review ①). This test measures that ``relay=None``
    still admits a board that ONE row ticks and ANOTHER does not — so the day
    per-row enforcement lands, this goes red and the copy is revisited with
    it.

    To stop a board leaving entirely, every row must drop it; the second half
    measures that too, so the copy's advice is not a guess.
    """
    # The ``bd`` fixture already opened ``relay1`` for this board; start from
    # every row closed so the union is exactly the two rows this test owns.
    store.set_allow_boards("relay1", [])
    store.add_relay("relayA", url="wss://a.example/", name="a")
    store.add_relay("relayB", url="wss://b.example/", name="b")
    store.set_allow_boards("relayA", ["shelter-zero"])
    store.set_allow_boards("relayB", [])

    # A ticks it, B does not. The inbound gate (relay=None) still admits it,
    # and naming B refuses it — that difference IS the documented limit.
    assert beads_relay.route_for("shelter-zero").board == "shelter-zero"
    with pytest.raises(beads_relay.BoardRouteNotAllowed):
        beads_relay.route_for("shelter-zero", relay="relayB")

    # Unticking it on every row closes it.
    store.set_allow_boards("relayA", [])
    with pytest.raises(beads_relay.BoardRouteNotAllowed):
        beads_relay.route_for("shelter-zero")


def test_allow_boards_narrows_to_strings_and_keeps_the_other_keys():
    """The narrowing rule, and the one-key write.

    ``beads.remote`` already drops a non-string rather than stringifying it
    (``beads_db._remote_section``); a Number here would become a board named
    ``"5"`` and a caller would be refused for a name nobody meant. And the
    write must not round-trip the row: a screen that never showed ``token``
    would drop it.
    """
    store.add_relay("relay1", url="wss://relay.example/", name="host",
                    token="secret", verify_tls=False)
    store.set_allow_boards("relay1", ["ok", 5, " ok ", None, "two"])
    rows = store.relays_config()
    assert rows[0]["allow_boards"] == ["ok", "two"]
    assert rows[0]["token"] == "secret"
    assert rows[0]["verify_tls"] is False

    # An empty list REMOVES the key rather than storing []: the two mean the
    # same thing, and a config that never used this feature does not grow a
    # line for it.
    store.set_allow_boards("relay1", [])
    assert "allow_boards" not in store.relays_config()[0]


def test_allow_boards_on_a_relay_that_is_not_configured_is_refused():
    """A save that would be silently inert is refused instead.

    "The gate is set" is what the caller reads a successful save as, so
    accepting the write onto a row that does not exist would be a lie the
    operator only finds out about when a board keeps refusing.
    """
    with pytest.raises(ValueError):
        store.set_allow_boards("no-such-relay", ["one"])
    assert store.allow_boards("no-such-relay") == []


def test_an_allow_list_does_not_migrate_a_legacy_relay_block():
    """D5: the storage shape is untouched, so a one-key write stays one key.

    A file on the legacy ``daemon.relay`` block must not be rewritten into
    ``daemon.relays: [...]`` by a gate toggle — that is a storage migration
    the operator asked for neither explicitly nor implicitly.
    """
    store.save({"daemon": {"relay": {"url": "wss://relay.example/",
                                     "name": "solo", "token": "t"}}})
    store.set_allow_boards("relay1", ["one"])
    doc = store.load()
    assert "relay" in doc["daemon"]
    assert "relays" not in doc["daemon"]
    assert doc["daemon"]["relay"]["allow_boards"] == ["one"]
    assert store.allow_boards("relay1") == ["one"]


def test_removing_a_workspace_drops_its_board_settings(tmp_path):
    """Defect 3 of the issue: the third cleanup site is the dangerous one.

    ``workspaces.remove`` used to drop the registry entry only, so
    re-registering the same name later resurrected the old override AND the
    old remote declaration — and, worst, put the board back on the wire
    without anyone re-deciding it.

    The .db paths come from ``tmp_path``: ``set_db`` takes an absolute path
    only, and ``/tmp/gone.db`` has no drive on Windows (claunch-5xqhd.3.4.2.1.2.1).
    """
    store.add_relay("relay1", url="wss://relay.example/", name="host")
    store.set_allow_boards("relay1", ["gone", "stays"])
    beads_db.set_db("gone", str(tmp_path / "gone.db"))
    beads_db.set_remote("gone", "some-machine")
    beads_db.set_db("stays", str(tmp_path / "stays.db"))

    store.drop_board_settings("gone")

    assert store.allow_boards("relay1") == ["stays"]
    assert beads_db.configured("gone") is None
    assert beads_db.remote_host("gone") is None
    assert beads_db.configured("stays") is not None


# --------------------------------------------------------------------------- #
# the one-time `claunch-default` backfill is gone (claunch-58gv7)
# --------------------------------------------------------------------------- #
def test_nothing_adds_the_retired_board_to_a_relay_any_more():
    """The backfill (claunch-6hhbz.2, D6=A) put ``claunch-default`` on every
    writable relay once. The board is retired, so the pass is gone: a fresh
    machine's relay hands out nothing it was not told to."""
    assert not hasattr(store, "migrate_default_board_allow")
    store.add_relay("relay1", url="wss://relay.example/", name="host")
    store.migrate_inbox_allow()
    assert store.allow_boards("relay1") == []


# --------------------------------------------------------------------------- #
# the listing carries remote boards (the surface that saw only half the fleet)
# --------------------------------------------------------------------------- #
def test_the_listing_carries_a_remote_board_and_its_host():
    """A board the fleet draws and the settings page did not.

    ``stray`` is neither a listed board nor a registered workspace, so
    before this the only surface that knew about it was
    ``Board._group_by_root`` — which reads ``beads.remote`` directly. A gate
    an operator cannot see a board on is a gate they cannot turn on for it.
    """
    beads_db.set_remote("stray", "wsl-host")
    # A pinned inbox is the local row here (no workspace is registered).
    (beads_db.inbox_root() / ".beads").mkdir(parents=True)
    beads_db.set_db(beads_db.INBOX_BOARD,
                    str(beads_db.inbox_root() / ".beads" / "beads.db"))
    rows = {row["board"]: row for row in beads_db.listing(None)}
    assert "stray" in rows
    assert rows["stray"]["transport"] == "remote"
    assert rows["stray"]["host"] == "wsl-host"
    # A local board carries the other value, and the field is on every row so
    # the card has one shape to render.
    default_row = rows[beads_db.INBOX_BOARD]
    assert default_row["transport"] == "local"
    assert default_row["host"] == ""




# --------------------------------------------------------------------------- #
# contract (가) link token + membership, the /peer/ops/file precedent
# --------------------------------------------------------------------------- #
class _FakeMesh:
    def __init__(self, name="gds6", links=None, wire_name=None):
        self.name = name
        self.wire_name = wire_name or name
        self.links = links or {}
        self.members = {}
        self.primary = False
        self.origin = ""


def _manager(mesh):
    manager = mesh_mod.MeshManager.__new__(mesh_mod.MeshManager)
    manager._meshes = {mesh.name: mesh}
    manager.peer_transport = None
    return manager


def test_a_missing_link_token_is_refused_and_no_request_is_made(bd, monkeypatch):
    """No token at all: the handler refuses before the relay runs.

    The caller here is a peer with no link; if this passed, the same relay
    would be open to every backend on a shared relay -- which is what
    ``/peer/sessions`` does and what this route must not copy.
    """
    mesh = _FakeMesh(links={"yusanghyun-D09": {"token_in": "right",
                                               "token_out": "out"}})
    manager = _manager(mesh)
    calls = []

    async def accept():
        return await manager.peer_beads_accept(
            "gds6", "yusanghyun-D09", "", "shelter-zero", "ready",
            {"limit": 1},
        )

    with pytest.raises(mesh_mod.MeshError):
        import asyncio
        asyncio.run(accept())
    assert bd.seen == [], "an unauthenticated call reached the tracker"


def test_a_wrong_link_token_is_refused(bd):
    """A token that is not this edge's is refused, with bd untouched."""
    mesh = _FakeMesh(links={"yusanghyun-D09": {"token_in": "right",
                                               "token_out": "out"}})
    manager = _manager(mesh)

    async def accept():
        return await manager.peer_beads_accept(
            "gds6", "yusanghyun-D09", "wrong", "shelter-zero", "ready",
            {"limit": 1},
        )

    with pytest.raises(mesh_mod.MeshError) as caught:
        import asyncio
        asyncio.run(accept())
    assert "bad mesh peer token" in str(caught.value)
    assert bd.seen == []


def test_the_right_token_admits_the_call(bd):
    """The control: same everything, only the token differs.

    Without this, the two refusals above would pass with the check deleted
    and every call refused for some unrelated reason.
    """
    mesh = _FakeMesh(links={"yusanghyun-D09": {"token_in": "right",
                                               "token_out": "out"}})
    manager = _manager(mesh)

    async def accept():
        return await manager.peer_beads_accept(
            "gds6", "yusanghyun-D09", "right", "shelter-zero", "ready",
            {"limit": 1},
        )

    import asyncio
    assert asyncio.run(accept()) == {"has_more": False, "items": []}
    assert bd.seen, "the admitted call never reached bd"


def test_the_route_answers_400_and_the_refused_wire_reason(bd, tmp_path):
    """The STATUS this route actually sends, read off the wire.

    Every other test in this file calls ``peer_beads_accept`` directly and so
    can only see the exception; none could see the HTTP status, and that gap
    is what let the handler's docstring claim 403 while the route answers
    400 (peer review of claunch-6hhbz.2). The translation that decides it is
    two hops away from here — ``peer_beads_accept`` raises ``MeshError`` and
    ``api.error_middleware``'s central arm maps that family to 400 — so a
    test at the exception level cannot reach it by construction.

    Both refusals are measured side by side, because the point is that the
    status does NOT separate them: an unknown board and a board the gate
    turns off both answer 400. What separates them on the caller's side is
    the wire reason, and only the gate's refusal carries one — the unknown
    board's arm predates this work and reports plain prose
    (``mesh.peer_beads_accept``'s ``BoardRouteUnknown`` arm, unchanged here).
    """
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import api as api_mod
    from claude_launcher.daemon.manager import SessionManager

    store.set_allow_boards("relay1", [])
    mesh = _FakeMesh(links={"yusanghyun-D09": {"token_in": "right",
                                               "token_out": "out"}})

    async def run():
        manager = SessionManager(
            idle_threshold=0.5, scrollback=100, restore_default=False
        )
        app = api_mod.build_app(
            manager, "secret", started_at=0.0, mesh=_manager(mesh),
            beads=beads_mod.Board(
                None, root_for=lambda cwd: tmp_path if cwd else None,
                backend=_LocalStub(),
            ),
            beads_board_root=Path("/nonexistent-root"),
        )
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            body = {"mesh": "gds6", "machine": "yusanghyun-D09",
                    "token": "right", "op": "ready", "payload": {"limit": 1}}
            refused = await client.post("/peer/beads/shelter-zero", json=body)
            assert refused.status == 400, (
                "the gate's refusal is a 400 on the wire; the docstring said "
                f"403 and the route said {refused.status}"
            )
            text = (await refused.json())["error"]
            assert beads_relay.WIRE_PREFIX + "refused" + beads_relay.WIRE_SUFFIX in text

            unknown = await client.post("/peer/beads/no-such-board", json=body)
            assert unknown.status == 400, unknown.status
            # Same status, and the gate's case is the one that carries the
            # machine-readable reason. Both being 400 is exactly why the
            # status cannot be the contract.
            assert beads_relay.reason_of(text) == "refused"
            other = (await unknown.json())["error"]
            assert "no board named 'no-such-board'" in other
        finally:
            await client.close()
            await manager.shutdown_all()

    asyncio_run(run())


# --------------------------------------------------------------------------- #
# the read-only probe (step 3)
# --------------------------------------------------------------------------- #
def test_the_probe_lists_the_boards_the_gate_names(bd):
    """The host answers "what would I hand out" without a board in the path.

    ``ready`` is a REAL round trip, not ``available()``: that one only says a
    link is wired, and the whole point of asking before declaring a board
    remote is the layer that failed. The fixture's fake bd answers ready.
    """
    import asyncio

    mesh = _FakeMesh(links={"yusanghyun-D09": {"token_in": "right",
                                               "token_out": "out"}})
    manager = _manager(mesh)
    answer = asyncio.run(
        manager.peer_beads_probe("gds6", "yusanghyun-D09", "right")
    )
    assert answer["relay"] == "beads"
    assert [r["board"] for r in answer["boards"]] == ["shelter-zero"]
    assert answer["boards"][0]["ready"] is True
    assert bd.seen, "the probe never reached bd — 'ready' was not measured"


def test_the_probe_does_not_report_a_board_the_gate_refuses(bd):
    """A board the host would refuse is not advertised as available."""
    import asyncio

    store.set_allow_boards("relay1", [])
    mesh = _FakeMesh(links={"yusanghyun-D09": {"token_in": "right",
                                               "token_out": "out"}})
    manager = _manager(mesh)
    answer = asyncio.run(
        manager.peer_beads_probe("gds6", "yusanghyun-D09", "right")
    )
    assert answer["boards"] == []
    assert bd.seen == [], "a refused board still reached bd"


def test_the_probe_carries_the_reason_a_board_is_not_ready(bd, monkeypatch):
    """A failure is the ``beads_relay.REASONS`` word, not a bare False."""
    import asyncio

    def refuse(*a, **k):
        raise beads_relay.RelayError("not_ready", "bd serve answered 503")

    monkeypatch.setattr(beads_relay, "call", refuse)
    mesh = _FakeMesh(links={"yusanghyun-D09": {"token_in": "right",
                                               "token_out": "out"}})
    manager = _manager(mesh)
    answer = asyncio.run(
        manager.peer_beads_probe("gds6", "yusanghyun-D09", "right")
    )
    assert answer["boards"][0]["ready"] is False
    assert answer["boards"][0]["reason"] == "not_ready"


def test_the_outbound_probe_tells_could_not_ask_from_refused():
    """``reachable`` is the setter's whole decision.

    ``reachable: False`` means "a save must go through anyway" (a host that
    is down for a minute is not a reason to make a setting unwritable), and
    ``reachable: True`` with the board missing is what refuses one. Folding
    the two would either refuse every save during an outage or store a
    declaration that refuses forever.
    """
    import asyncio

    class Manager(mesh_mod.MeshManager):
        pass

    manager = mesh_mod.MeshManager.__new__(mesh_mod.MeshManager)
    manager.peer_transport = None

    async def side(*a, **k):
        raise mesh_mod.MeshError("no mesh named 'gds6'")

    manager.peer_http_json = side
    answer = asyncio.run(manager.probe_remote_boards("wsl-host"))
    assert answer["reachable"] is False
    assert answer["reason"] == "no_link"
    assert answer["boards"] == []
    assert answer["rows"] == []

    async def good(*a, **k):
        return {"relay": "beads", "boards": [
            {"board": "one", "ready": True, "reason": ""},
            {"board": "two", "ready": False, "reason": "not_ready"},
        ]}

    manager.peer_http_json = good
    answer = asyncio.run(manager.probe_remote_boards("wsl-host"))
    assert answer["reachable"] is True
    assert answer["boards"] == ["one"]          # ready right now
    assert answer["served"] == ["one", "two"]    # has a route, ready or not
    assert answer["serves"] == {"one": True, "two": False}
    # The host's rows, for the settings screen (claunch-tbsay.1).
    assert answer["rows"] == [
        {"board": "one", "ready": True, "reason": "", "detail": ""},
        {"board": "two", "ready": False, "reason": "not_ready", "detail": ""},
    ]


# --------------------------------------------------------------------------- #
# claunch-tbsay.2: a machine linked by more than one local mesh
# --------------------------------------------------------------------------- #
def _multi_link_manager(names, transport):
    """A manager whose meshes ``names`` (in this insertion order) all link
    ``box``, each with its own outbound token ``out-<name>``."""
    manager = mesh_mod.MeshManager.__new__(mesh_mod.MeshManager)
    manager.peer_lister = None
    manager.peer_transport = transport
    manager._meshes = {
        name: _FakeMesh(name=name, links={"box": {"token_in": "t",
                                                  "token_out": f"out-{name}"}})
        for name in names
    }
    manager._machine = "me"
    return manager


def _refusal(path, detail):
    # The exact shape ``_wire_federation``'s transport raises on HTTP >= 400.
    return mesh_mod.MeshError(f"peer 'box' rejected {path}: {detail}")


@pytest.mark.parametrize("names", [["specmesh", "gds6"],
                                   ["specmesh", "mesh-0826", "gds6"]])
def test_several_meshes_linking_one_machine_still_make_the_board_call(names):
    """Two or three meshes on one machine used to refuse every board call
    ("N meshes link 'box' -- say which"). The host authenticates with the mesh
    and nothing else, so the call goes out on the first link in NAME order --
    not insertion order, which the meshes above deliberately do not follow."""
    import asyncio
    calls = []

    async def transport(machine, path, body):
        calls.append((machine, body["mesh"], body["token"]))
        return {"items": []}

    manager = _multi_link_manager(names, transport)
    answer = asyncio.run(manager.peer_http_json("box", "/peer/beads/b", {}))
    assert answer == {"items": []}
    assert calls == [("box", "gds6", "out-gds6")]


def test_a_link_the_host_refuses_falls_through_to_the_next_link():
    """First link refused (stale token), second admitted: the call succeeds
    on the second, and the links were tried in name order."""
    import asyncio
    calls = []

    async def transport(machine, path, body):
        calls.append(body["mesh"])
        if body["mesh"] == "gds6":
            raise _refusal(path, "bad mesh peer token")
        if body["mesh"] == "mesh-0826":
            raise _refusal(path, "no mesh named 'mesh-0826'")
        return {"ok": True}

    manager = _multi_link_manager(["specmesh", "mesh-0826", "gds6"], transport)
    answer = asyncio.run(manager.peer_http_json("box", "/peer/beads/b", {}))
    assert answer == {"ok": True}
    assert calls == ["gds6", "mesh-0826", "specmesh"]


def test_every_link_refused_reports_the_refusal_as_unauthorized():
    import asyncio
    calls = []

    async def transport(machine, path, body):
        calls.append(body["mesh"])
        raise _refusal(path, "bad mesh peer token")

    manager = _multi_link_manager(["b-mesh", "a-mesh"], transport)
    with pytest.raises(mesh_mod.MeshError) as caught:
        asyncio.run(manager.peer_http_json("box", "/peer/beads/b", {}))
    assert calls == ["a-mesh", "b-mesh"]
    error = beads_mod._remote_error(caught.value, "box", "b")
    assert str(error).startswith(
        beads_relay.reason_text("unauthorized", machine="box", board="b")), str(error)


def test_a_refusal_after_the_link_was_admitted_is_not_retried():
    """A board-layer refusal (it carries a wire reason) and an unreachable
    relay are the host's answer for every link alike: raised on the first
    link, the other links are not tried."""
    import asyncio
    board_refusal = _refusal("/peer/beads/b", beads_relay.wire_reason(
        beads_relay.RelayError("unauthorized", "bd serve answered 401")))
    for exc in (board_refusal, mesh_mod.PeerUnreachable("relay down")):
        calls = []

        async def transport(machine, path, body, exc=exc):
            calls.append(body["mesh"])
            raise exc

        manager = _multi_link_manager(["b-mesh", "a-mesh"], transport)
        with pytest.raises(mesh_mod.MeshError) as caught:
            asyncio.run(manager.peer_http_json("box", "/peer/beads/b", {}))
        assert caught.value is exc
        assert calls == ["a-mesh"]


def test_no_mesh_linking_the_machine_is_still_no_relay_link():
    import asyncio
    called = []

    async def transport(machine, path, body):
        called.append(machine)
        return {}

    manager = _multi_link_manager([], transport)
    manager._meshes = {"gds6": _FakeMesh(
        name="gds6", links={"other": {"token_in": "t", "token_out": "o"}})}
    with pytest.raises(mesh_mod.MeshError) as caught:
        asyncio.run(manager.peer_http_json("box", "/peer/beads/b", {}))
    assert "no relay link to 'box'" in str(caught.value)
    assert not called
    assert str(beads_mod._remote_error(caught.value, "box", "b")).startswith(
        "remote: no relay link to box")


# --------------------------------------------------------------------------- #
# contract (마) five failure reasons, kept apart
# --------------------------------------------------------------------------- #
def test_the_five_reasons_do_not_collapse_into_one_false():
    """``available()`` is a bool; the REASON is what an operator acts on.

    "br is not installed", "no link", "no board route", "not ready" and
    "unauthorized" are five different fixes. Folding them into one ``False``
    -- which is what a bare bool does -- is what leaves a vanished remote
    board with no cause in the view.
    """
    local = beads_relay.reason_text("local_missing")
    assert local.startswith("local: ")
    for reason in ("no_link", "no_route", "not_ready", "unauthorized"):
        line = beads_relay.reason_text(reason, machine="m", board="b")
        assert line.startswith("remote: "), reason
    assert len({
        beads_relay.reason_text("local_missing"),
        beads_relay.reason_text("no_link", machine="m"),
        beads_relay.reason_text("no_route", machine="m"),
        beads_relay.reason_text("not_ready", machine="m"),
        beads_relay.reason_text("unauthorized", machine="m"),
    }) == 5


def test_a_404_from_bd_is_a_no_route_failure(bd, monkeypatch):
    """A board host with no such route is its own reason, not "not ready".

    The operation has to be one the call policy ALLOWS, or the whitelist
    refuses it before a socket is opened and the 404 this test is about never
    happens (claunch-06xx6). So the route is redirected here under the
    allowed name ``stats`` rather than registered under a made-up one.
    """
    route = _route()
    monkeypatch.setattr(beads_relay, "OPERATIONS",
                        {**beads_relay.OPERATIONS,
                         "stats": ("GET", "/v0/beads/no-such-thing")})
    with pytest.raises(beads_relay.RelayError) as caught:
        route.request("stats", {})
    assert caught.value.reason == "no_route"


def test_a_404_for_a_missing_issue_is_not_found_not_no_route(bd):
    """bd serve answers 404 ``not_found`` for an unknown issue AND for an
    unknown route; the detail is what tells them apart (claunch-gjox8).

    Before the split every 404 was ``no_route``, so asking a remote board for
    an id it does not hold sent the operator to look for a missing board
    route. The route case stays ``no_route`` --
    :func:`test_a_404_from_bd_is_a_no_route_failure` pins it.
    """
    route = _route()
    with pytest.raises(beads_relay.RelayError) as caught:
        route.request("get", {"id": "no-such-issue"})
    assert caught.value.reason == "not_found", caught.value
    assert beads_relay.ISSUE_NOT_FOUND_DETAIL in caught.value.detail
    assert "route" not in beads_relay.reason_text(
        "not_found", machine="host", board="shelter-zero")
    # The request did reach bd's issue route: the 404 is bd's answer, not a
    # refusal before the socket.
    assert bd.seen[-1]["path"].startswith("/v0/beads/issues/no-such-issue")


def test_a_401_from_bd_is_unauthorized(bd, monkeypatch):
    """A missing/unreadable token file is ``unauthorized``, not unreachable."""
    route = _route()
    monkeypatch.setenv(beads_relay.TOKEN_ENV, "/nonexistent/token-file")
    with pytest.raises(beads_relay.RelayError) as caught:
        route.request("ready", {"limit": 1})
    assert caught.value.reason == "unauthorized"


def test_an_unreachable_port_is_its_own_reason(monkeypatch, tmp_path):
    """Nothing listening is "unreachable", which sends an operator to the
    host, not to its configuration.

    The port is one the kernel just handed out and took back, refused at
    once. The discard port 9 is not refused on WSL2 but left unanswered, so
    this test waited out the relay's 20 s CALL_TIMEOUT (claunch-m8ini); the
    relay reads a refusal and a timeout alike as ``unreachable``."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    monkeypatch.setenv(beads_relay.ADDR_ENV, f"127.0.0.1:{port}")
    monkeypatch.delenv(beads_relay.TOKEN_ENV, raising=False)
    route = beads_relay.BoardRoute(board="b", db=str(tmp_path / "x.db"))
    with pytest.raises(beads_relay.RelayError) as caught:
        route.request("ready", {"limit": 1})
    assert caught.value.reason == "unreachable"


# --------------------------------------------------------------------------- #
# the RemoteBackend: what it carries, and what it refuses instead of faking
# --------------------------------------------------------------------------- #
class FakeLink:
    """Records what the backend asked the link for."""

    def __init__(self, answer=None, raises=None):
        self.calls = []
        self.answer = answer or {"has_more": False, "items": []}
        self.raises = raises

    async def __call__(self, machine, path, body):
        self.calls.append((machine, path, body))
        if self.raises is not None:
            raise self.raises
        return self.answer


def test_the_backend_declares_remote_transport():
    """A backend that does not say which side it is on is refused by Board;
    and ``remote`` is what makes config writes refuse."""
    backend = beads_mod.RemoteBackend("host", "board")
    assert backend.transport == "remote"


def test_an_unmapped_argv_is_refused_not_answered_empty():
    """The whole point: an empty board and a failed call must not look alike.

    ``Board.issues`` caches whatever it gets, so an empty answer for an
    unmappable command would paint a board with nothing on it -- the exact
    failure this epic exists to remove.
    """
    backend = beads_mod.RemoteBackend("host", "board")
    with pytest.raises(beads_mod.RemoteUnsupported) as caught:
        backend._operation([cli_beads.BINARY, "--db", "/x/beads.db",
                            "search", "x", "--all"])
    assert "claunch-6hhbz" in str(caught.value)


def test_list_is_mapped_onto_bds_query_vocabulary():
    """``sort=updated_at`` has no bd equivalent, and is neither guessed nor
    dropped any more (claunch-6hhbz.1).

    Substituting ``priority`` would assert an ordering nobody asked for;
    dropping the key while keeping ``limit`` let the host cut N rows in ITS
    order and the page re-sort only those. One ``list`` request cannot carry
    the sort, so the single-operation mapping refuses it, and
    :meth:`RemoteBackend.run` reads the whole board and orders it here
    (``tests/test_remote_backend_argv.py`` measures that path). The rest of
    the query still maps when the sort is one bd knows.
    """
    backend = beads_mod.RemoteBackend("host", "board")
    with pytest.raises(beads_mod.RemoteUnsupported):
        backend._operation(
            [cli_beads.BINARY, "--db", "/x/beads.db", "list", "--all",
             "--limit", "5", "--sort", "updated_at", "--status", "open"])
    op, payload = backend._operation(
        [cli_beads.BINARY, "--db", "/x/beads.db", "list", "--all", "--limit", "5",
         "--sort", "priority", "--status", "open"]
    )
    assert op == "list"
    assert payload["all"] is True
    assert payload["limit"] == 5
    assert payload["sort"] == "priority"
    assert payload["status"] == "open"


def test_a_sort_name_bd_knows_is_carried():
    """The control: a mappable sort still travels."""
    backend = beads_mod.RemoteBackend("host", "board")
    _, payload = backend._operation([cli_beads.BINARY, "list", "--sort", "created_at"])
    assert payload["sort"] == "created"


def test_show_is_mapped_to_a_single_issue_get():
    backend = beads_mod.RemoteBackend("host", "board")
    assert backend._operation([cli_beads.BINARY, "show", "x-1"]) == ("get", {"id": "x-1"})


def test_a_run_carries_the_board_in_the_path_and_returns_json_text():
    """The reply is JSON text so ``Board.br``'s parsing is unchanged."""
    link = FakeLink(answer={"items": [{"id": "x-1"}]})
    backend = beads_mod.RemoteBackend("host", "board", transport=link)

    import asyncio
    code, out, err = asyncio.run(backend.run([cli_beads.BINARY, "list", "--all"], "/x"))
    assert code == 0 and err == ""
    assert json.loads(out) == {"items": [{"id": "x-1"}]}
    machine, path, body = link.calls[0]
    assert machine == "host"
    assert path == "/peer/beads/board"
    assert body["op"] == "list"


def test_the_remote_backend_never_declares_statuses():
    """``ensure`` is a ``config.set``; the board host owns its configuration."""
    backend = beads_mod.RemoteBackend("host", "board")

    import asyncio
    assert asyncio.run(backend.ensure(Path("/x/.beads"))) is False


def test_exists_asks_the_link_not_the_local_disk():
    """``ref.exists()`` is an ``is_file`` here, and the board is elsewhere.

    ``available()`` on this backend means "the link is wired" (it must not
    probe: twelve call sites ask it synchronously on the event loop), so the
    answer here is about the wiring, not about a file under ``/nowhere``.
    """
    link = FakeLink(answer={"has_more": False, "items": []})
    backend = beads_mod.RemoteBackend("host", "board", transport=link)
    ref = beads_db.BoardRef(name="board", root="/nowhere",
                            db="/nowhere/beads.db")

    import asyncio
    assert asyncio.run(backend.exists(ref)) is True
    assert backend.available() is True
    assert not link.calls, "exists() must not make a round trip on a bool"


def test_an_unwired_backend_answers_false_without_a_probe():
    """No link wired: ``available()`` is False and nothing was called."""
    backend = beads_mod.RemoteBackend("host", "board")
    assert backend.available() is False
    assert backend.unavailable_reason() is None  # nothing failed yet


def test_a_broken_link_sets_a_reason_on_the_failing_call():
    """The reason is learned from the CALL, and rides beside the message.

    ``available()`` is a wiring check; reachability is reported where it is
    actually discovered. A view that showed only a bool would fold five
    different fixes into one False.
    """
    link = FakeLink(raises=RuntimeError("no relay link to host"))
    backend = beads_mod.RemoteBackend("host", "board", transport=link)

    import asyncio
    with pytest.raises(beads_mod.RemoteUnavailable) as caught:
        asyncio.run(backend._call("ready", {"limit": 1}))
    assert "no relay link" in str(caught.value)
    assert backend.unavailable_reason() is not None
    assert "no relay link" in backend.unavailable_reason()


def test_a_successful_call_clears_the_reason():
    """A link that comes back stops reporting the old failure."""
    link = FakeLink(answer={"has_more": False, "items": []})
    backend = beads_mod.RemoteBackend("host", "board", transport=link)
    backend._reason = "remote: bd serve unreachable — stale"

    import asyncio
    asyncio.run(backend._call("ready", {"limit": 1}))
    assert backend.unavailable_reason() is None


# --------------------------------------------------------------------------- #
# contract (다) relay name duplication
# --------------------------------------------------------------------------- #
def test_a_name_on_two_relays_is_recorded_not_silently_pinned():
    """``peer_list`` keeps the first relay that answered for a name.

    For a message that is only a retry; for a board call it is the "the link
    is up but br 404s" symptom with no visible cause. The pool records the
    duplication so the board route can refuse it explicitly.
    """
    from claude_launcher.daemon.relay_uplink import RelayPool

    class Uplink:
        def __init__(self, ident, names):
            self.id = ident
            self.url = f"wss://{ident}/"
            self.connected = True
            self.peering = True
            self.listing = True
            self._names = names

        async def peer_list(self, timeout=10.0):
            return self._names

    pool = RelayPool([Uplink("relay-a", ["box", "shared"]),
                      Uplink("relay-b", ["shared"])])

    import asyncio
    names = asyncio.run(pool.peer_list())
    assert "shared" in names          # still listed once
    dupes = pool.duplicate_peers()
    assert list(dupes) == ["shared"]
    assert sorted(dupes["shared"]) == ["relay-a", "relay-b"]


def test_a_board_call_to_a_duplicated_name_is_refused():
    """The refusal itself, in front of the call, with a lister that OWNS it."""
    class Lister:
        def duplicate_peers(self):
            return {"box": ["relay-a", "relay-b"]}

    manager = mesh_mod.MeshManager.__new__(mesh_mod.MeshManager)
    manager.peer_lister = Lister()
    mesh = _FakeMesh(name="gds6", links={"box": {"token_in": "t",
                                                 "token_out": "o"}})
    manager._meshes = {"gds6": mesh}

    import asyncio
    with pytest.raises(mesh_mod.MeshError) as caught:
        asyncio.run(manager.peer_http_json("box", "/peer/beads/b", {}))
    assert "2 relays" in str(caught.value)
    assert "which relay answers first decides the route" in str(caught.value)


def test_a_bound_pool_method_still_refuses_a_duplicated_name():
    """The shape the DAEMON actually binds: a bound method, not the pool.

    ``daemon/__main__.py:1008`` binds ``uplink.peer_list`` -- a bound method
    of :class:`RelayPool`. ``duplicate_peers`` is on the POOL, so reading it
    off the bound method finds nothing and the whole check was skipped
    (measured: the transport was called for a name on two relays). This is
    the regression test for that; the test above passes with the broken
    build because it binds an object that owns the method.
    """
    from claude_launcher.daemon.relay_uplink import RelayPool

    class Uplink:
        def __init__(self, ident, names):
            self.id = ident
            self.url = f"wss://{ident}/"
            self.connected = True
            self.peering = True
            self.listing = True
            self._names = names

        async def peer_list(self, timeout=10.0):
            return self._names

    pool = RelayPool([Uplink("relay-a", ["box"]), Uplink("relay-b", ["box"])])
    import asyncio
    asyncio.run(pool.peer_list())

    called = []

    async def transport(machine, path, body):
        called.append(machine)
        return {}

    manager = mesh_mod.MeshManager.__new__(mesh_mod.MeshManager)
    # Exactly what __main__ does: the bound method, not the pool.
    manager.peer_lister = pool.peer_list
    manager.peer_transport = transport
    manager._meshes = {"gds6": _FakeMesh(
        name="gds6", links={"box": {"token_in": "t", "token_out": "o"}})}
    # The private attribute, because the property setter walks every mesh's
    # identity and :class:`_FakeMesh` carries only what these tests ask of it.
    manager._machine = "me"

    with pytest.raises(mesh_mod.MeshError) as caught:
        asyncio.run(manager.peer_http_json("box", "/peer/beads/b", {}))
    assert "2 relays" in str(caught.value)
    assert not called, "a duplicated name reached the transport"


# --------------------------------------------------------------------------- #
# contract (마) the reason survives the trip back to the caller
# --------------------------------------------------------------------------- #
def test_the_board_host_puts_the_reason_on_the_wire(bd, monkeypatch):
    """The HOP is what this pins, and it is the hop that was losing it.

    Driven through the real ``peer_beads_accept``: bd answers 404, and what
    the caller receives must still say ``no_route``. Without this test the
    token could be dropped at the hop (``MeshError(str(exc))``) and every
    other test in this file would stay green -- measured: reverting the hop
    left all eight reason tests passing.
    """
    # ``stats`` is in the call policy's ALLOW list, so the request reaches
    # the socket and the 404 this test is about can happen. A made-up name
    # would be refused by the whitelist first, and the hop under test would
    # never run (claunch-06xx6).
    monkeypatch.setattr(beads_relay, "OPERATIONS",
                        {**beads_relay.OPERATIONS,
                         "stats": ("GET", "/v0/beads/no-such-route")})
    mesh = _FakeMesh(links={"yusanghyun-D09": {"token_in": "right",
                                               "token_out": "out"}})
    manager = _manager(mesh)

    async def accept():
        return await manager.peer_beads_accept(
            "gds6", "yusanghyun-D09", "right", "shelter-zero", "stats", {})

    import asyncio
    with pytest.raises(mesh_mod.MeshError) as caught:
        asyncio.run(accept())
    assert beads_relay.reason_of(str(caught.value)) == "no_route", str(caught.value)
    # ...and the caller's side reads it back as the same layer, not a guess.
    error = beads_mod._remote_error(caught.value, "host", "shelter-zero")
    assert str(error).startswith(
        beads_relay.reason_text("no_route", machine="host",
                                board="shelter-zero")), str(error)


def test_a_missing_issue_crosses_the_hop_as_not_found(bd):
    """Through the real ``peer_beads_accept``: bd answers 404 for an unknown
    issue, the caller reads ``not_found``, and its error is neither a board
    failure nor a word about a route (claunch-gjox8).

    The message still carries bd's words, which is what :func:`beads._not_found`
    reads to look on the next board and what the API turns into a 404.
    """
    mesh = _FakeMesh(links={"yusanghyun-D09": {"token_in": "right",
                                               "token_out": "out"}})
    manager = _manager(mesh)

    async def accept():
        return await manager.peer_beads_accept(
            "gds6", "yusanghyun-D09", "right", "shelter-zero", "get",
            {"id": "no-such-issue"})

    import asyncio
    with pytest.raises(mesh_mod.MeshError) as caught:
        asyncio.run(accept())
    assert beads_relay.reason_of(str(caught.value)) == "not_found", str(caught.value)
    error = beads_mod._remote_error(caught.value, "host", "shelter-zero")
    assert isinstance(error, beads_mod.RemoteIssueNotFound), repr(error)
    assert not isinstance(error, beads_mod.RemoteUnavailable)
    assert "route" not in str(error), str(error)
    assert beads_mod.not_found(error), str(error)


def test_an_older_host_labelling_a_missing_issue_no_route_still_reads_not_found():
    """A board host from before claunch-gjox8 sends ``no_route`` for every
    bd 404; bd's detail rides along and says it was a missing issue.

    The two daemons of a link restart onto new code at different times, so
    the caller cannot assume the host already splits the 404.
    """
    old_host = beads_relay.wire_reason(beads_relay.RelayError(
        "no_route", "bd serve answered 404: no issue or wisp with that id"))
    error = beads_mod._remote_error(
        RuntimeError(f"peer 'host' rejected /peer/beads/b: {old_host}"),
        "host", "b")
    assert isinstance(error, beads_mod.RemoteIssueNotFound), repr(error)
    assert "route" not in str(error).split(" — ")[0], str(error)
    # ...and a real missing route from the same older host is still one.
    route_gone = beads_relay.wire_reason(beads_relay.RelayError(
        "no_route", "bd serve answered 404: no such route on this server"))
    error = beads_mod._remote_error(RuntimeError(route_gone), "host", "b")
    assert isinstance(error, beads_mod.RemoteUnavailable), repr(error)
    assert str(error).startswith(
        beads_relay.reason_text("no_route", machine="host", board="b"))


def test_a_missing_issue_leaves_the_remote_board_reachable():
    """``RemoteBackend._call`` keeps ``unavailable_reason`` clear for a missing
    issue: the board answered, so the Beads page must not paint it as a board
    that cannot be reached (claunch-gjox8). A real failure still sets it."""
    wire = beads_relay.wire_reason(beads_relay.RelayError(
        "not_found", "bd serve answered 404: no issue or wisp with that id"))

    async def transport(machine, path, body):
        raise RuntimeError(f"peer {machine!r} rejected {path}: {wire}")

    backend = beads_mod.RemoteBackend("host", "b", transport=transport)
    import asyncio
    with pytest.raises(beads_mod.RemoteIssueNotFound):
        asyncio.run(backend._call("get", {"id": "nope"}))
    assert backend.unavailable_reason() is None

    async def down(machine, path, body):
        raise RuntimeError(beads_relay.wire_reason(
            beads_relay.RelayError("not_ready", "bd serve answered 503")))

    backend = beads_mod.RemoteBackend("host", "b", transport=down)
    with pytest.raises(beads_mod.RemoteUnavailable):
        asyncio.run(backend._call("get", {"id": "nope"}))
    assert backend.unavailable_reason(), "a failed layer must still be named"


def test_the_first_board_call_refuses_without_a_prior_listing():
    """A fresh daemon has never listed, and the FIRST call must still refuse.

    ``peer_list`` runs on demand and never at boot, so ``duplicate_peers()``
    is empty on a just-started daemon -- and an empty answer there means
    "nobody has looked", not "no name is on two relays". Read as the latter,
    the first board call crossed whichever relay answered first, which is the
    "link is up but the board 404s" symptom contract (다) exists to refuse.
    The reviewer measured exactly this on a pool that had never listed.

    The listing below is left UNSETTLED on purpose: no ``peer_list`` call
    before the board call.
    """
    from claude_launcher.daemon.relay_uplink import RelayPool

    class Uplink:
        def __init__(self, ident):
            self.id = ident
            self.url = f"wss://{ident}/"
            self.connected = True
            self.peering = True
            self.listing = True

        async def peer_list(self, timeout=10.0):
            return ["box"]

    pool = RelayPool([Uplink("relay-a"), Uplink("relay-b")])
    assert pool.duplicate_peers() == {}          # nothing has looked yet
    assert pool.peers_listed() is False

    called = []

    async def transport(machine, path, body):
        called.append(machine)
        return {}

    manager = mesh_mod.MeshManager.__new__(mesh_mod.MeshManager)
    manager.peer_lister = pool.peer_list
    manager.peer_transport = transport
    manager._meshes = {"gds6": _FakeMesh(
        name="gds6", links={"box": {"token_in": "t", "token_out": "o"}})}
    manager._machine = "me"

    import asyncio
    with pytest.raises(mesh_mod.MeshError) as caught:
        asyncio.run(manager.peer_http_json("box", "/peer/beads/b", {}))
    assert "2 relays" in str(caught.value)
    assert not called, "the first board call crossed a duplicated route"
    assert pool.peers_listed() is True


def test_a_listing_that_fails_refuses_instead_of_passing():
    """"Could not tell" is not "not duplicated".

    Every relay down leaves ``duplicate_peers()`` empty. Reading that as
    safety would let the board call cross an ambiguous route -- the same
    window the cold-start test covers, one layer down. The refusal names the
    reason (the listing failed), so an operator sees the relay problem.
    """
    from claude_launcher.daemon.relay_uplink import RelayPool

    class Dead:
        def __init__(self):
            self.id = "relay-a"
            self.url = "wss://relay-a/"
            self.connected = True
            self.peering = True
            self.listing = True

        async def peer_list(self, timeout=10.0):
            raise RuntimeError("relay-a: no route to host")

    pool = RelayPool([Dead()])
    called = []

    async def transport(machine, path, body):
        called.append(machine)
        return {}

    manager = mesh_mod.MeshManager.__new__(mesh_mod.MeshManager)
    manager.peer_lister = pool.peer_list
    manager.peer_transport = transport
    manager._meshes = {"gds6": _FakeMesh(
        name="gds6", links={"box": {"token_in": "t", "token_out": "o"}})}
    manager._machine = "me"

    import asyncio
    with pytest.raises(mesh_mod.MeshError) as caught:
        asyncio.run(manager.peer_http_json("box", "/peer/beads/b", {}))
    assert "cannot rule out a duplicated relay name" in str(caught.value)
    assert not called
    assert pool.peers_listed() is False


def test_the_reason_survives_the_text_only_hop_home():
    """401, 503 and 404 must not collapse into one label.

    The board host's refusal crosses two hops that carry only text: it
    becomes ``MeshError(str(exc))`` here and an exception message at the
    worker's transport. Re-guessing the layer from that prose mapped all
    three onto ``no_route`` (the reviewer measured it). The token keeps the
    reason readable.
    """
    mapping = {
        "unauthorized": beads_relay.RelayError(
            "unauthorized", "bd serve answered 401: bad token"),
        "not_ready": beads_relay.RelayError(
            "not_ready", "bd serve answered 503"),
        "no_route": beads_relay.RelayError(
            "no_route", "bd serve answered 404: no such route"),
    }
    seen = set()
    for expected, exc in mapping.items():
        wire = beads_relay.wire_reason(exc)
        # What the worker's transport hands back is only this string.
        assert beads_relay.reason_of(wire) == expected
        error = beads_mod._remote_error(RuntimeError(wire), "host", "board")
        line = str(error)
        assert line.startswith(beads_relay.REASONS[expected].format(
            machine="host", board="board")), line
        seen.add(line.split(" —")[0])
    assert len(seen) == 3, f"the three layers collapsed: {seen}"


def test_a_refusal_without_the_token_still_falls_back_to_prose():
    """An older board host sends no token; the prose path still answers.

    ``_meshes_linking`` and ``peer_http_json`` refuse on the CALLER's daemon,
    before a relay is crossed, so their messages can never carry the token.
    The review measured this one: "no relay link to <machine>" fell through
    the default and the view blamed a board route that was never asked for.
    """
    assert beads_relay.reason_of("MeshError: something else entirely") is None
    error = beads_mod._remote_error(
        RuntimeError("no relay link to 'host' — this daemon holds no mesh "
                     "edge to that machine"), "host", "board")
    assert str(error).startswith("remote: no relay link to host"), str(error)

    duped = beads_mod._remote_error(
        RuntimeError("'host' is registered on 2 relays (relay-a, relay-b) — "
                     "a board relay needs one name on exactly one relay"),
        "host", "board")
    assert str(duped).startswith(
        "remote: host is registered on more than one relay"), str(duped)


def test_the_reason_is_read_through_the_prose_a_hop_adds_in_front():
    """The token does NOT arrive at position zero in production.

    ``_wire_federation``'s ``peer_call`` raises
    ``MeshError(f"peer {machine!r} rejected {path}: {detail}")``, so a real
    refusal reaches ``_remote_error`` with the token in the middle. A
    ``startswith`` test -- the narrowest reading -- would fall back to prose
    guessing on every real call, which is the collapse the token exists to
    stop.
    """
    wire = beads_relay.wire_reason(
        beads_relay.RelayError("unauthorized", "bd serve answered 401"))
    hop = f"peer 'host' rejected /peer/beads/b: {wire}"
    assert beads_relay.reason_of(hop) == "unauthorized"
    assert str(beads_mod._remote_error(RuntimeError(hop), "host", "b")).startswith(
        beads_relay.reason_text("unauthorized", machine="host", board="b"))


def test_a_tracker_error_body_cannot_write_the_reason_token(bd, monkeypatch):
    """A body that spells the token must not be read as the layer.

    ``bd serve`` echoes request content in some error bodies, so a string a
    caller sent can come back inside one. The token is transport this code
    writes, and a body is not allowed to write it. Driven through the REAL
    HTTP path (a 503 whose body spells the token), and the answer must stay
    ``not_ready`` -- the status -- rather than becoming ``unauthorized``.
    """
    route = _route()
    # ``stats`` is allowed by the call policy, so the 503 body below is what
    # the caller actually sees. Under a made-up name the whitelist would
    # refuse first and this test would measure the whitelist instead of the
    # body-echo guard (claunch-06xx6).
    monkeypatch.setattr(beads_relay, "OPERATIONS",
                        {**beads_relay.OPERATIONS,
                         "stats": ("GET", "/v0/beads/forged")})
    with pytest.raises(beads_relay.RelayError) as caught:
        route.request("stats", {})
    assert caught.value.reason == "not_ready", caught.value.reason
    assert beads_relay.WIRE_PREFIX not in caught.value.detail
    assert beads_relay.reason_of(caught.value.detail) is None


def test_the_error_detail_helper_cuts_the_token_out_of_the_body():
    """The narrow unit, so a refactor of the 503 route keeps the guard."""
    forged = beads_relay.WIRE_PREFIX + "unauthorized" + beads_relay.WIRE_SUFFIX
    import urllib.error
    body = json.dumps({"detail": f"upstream said {forged} sorry"}).encode()

    class _Err(urllib.error.HTTPError):
        def read(self, *a):
            return body

    detail = beads_relay._error_detail(
        _Err("http://x/", 503, "Service Unavailable", {}, None))
    assert beads_relay.WIRE_PREFIX not in detail, detail
    assert beads_relay.reason_of(detail) is None
    assert "503" in detail


# --------------------------------------------------------------------------- #
# the Board, wired for remote boards (fleet_view, per-board transport)
# --------------------------------------------------------------------------- #
def _wired_board(tmp_path, machine="host", link=None, registry=None):
    """A Board whose board ``shelter-zero`` is declared remote."""
    registry = registry or {"shelter-zero": "host"}
    return beads_mod.Board(
        None,
        root_for=lambda cwd: tmp_path if cwd else None,
        backend=_LocalStub(),
        remote_for=lambda name: registry.get(name),
        remote_transport=link,
    )


class _LocalStub:
    """A local backend that reports the binary present and records nothing."""

    transport = "local"

    def __init__(self):
        self.calls = []

    async def run(self, argv, cwd):
        self.calls.append(list(argv))
        return 0, "[]", ""

    async def exists(self, ref):
        return False

    async def ensure(self, beads_dir):
        return False

    def available(self):
        return True

    async def capabilities(self):
        return set()


def test_the_board_hands_a_remote_board_to_the_remote_backend(tmp_path, monkeypatch):
    """A board named in ``beads.remote`` does not go to local ``br``."""
    monkeypatch.setattr(beads_db, "configured",
                        lambda n, doc=None: str(tmp_path / "x" / ".beads" / "beads.db"))
    link = FakeLink(answer={"has_more": False, "items": []})
    local = _LocalStub()
    board = beads_mod.Board(
        None, root_for=lambda cwd: tmp_path if cwd else None,
        backend=local, remote_for=lambda name: "host", remote_transport=link,
    )
    # ref_for resolves the board's name through the registry the monkeypatch
    # answers; force that resolution to the name the remote registry knows.
    monkeypatch.setattr(board, "_remote_for", lambda name: "host")
    backend = board.backend_for(tmp_path)
    assert isinstance(backend, beads_mod.RemoteBackend)
    assert board.transport_for(tmp_path) == "remote"


def test_a_board_not_in_the_remote_registry_stays_local(tmp_path):
    """The absent case must stay permissive: that is every board today."""
    local = _LocalStub()
    board = beads_mod.Board(
        None, root_for=lambda cwd: tmp_path if cwd else None,
        backend=local, remote_for=lambda name: None,
    )
    assert board.backend_for(tmp_path) is local
    assert board.transport_for(tmp_path) == "local"


def test_fleet_view_does_not_bail_when_local_br_is_missing_but_a_board_is_remote(
        tmp_path, monkeypatch):
    """The step's completion evidence: a daemon with no ``br`` shows the
    remote board instead of returning "br is not installed" immediately.

    This is the failure the epic measured on the worker host -- local
    ``available()`` was False, so the remote board was never even attempted.
    """
    class NoBr(_LocalStub):
        def available(self):
            return False

    link = FakeLink(answer={"has_more": False, "items": [{"id": "x-1"}]})
    board = beads_mod.Board(
        None, root_for=lambda cwd: tmp_path if cwd else None,
        backend=NoBr(), remote_for=lambda name: "host",
        remote_transport=link,
    )
    monkeypatch.setattr(beads_db, "all_remote", lambda doc=None: {"b": "host"})
    monkeypatch.setattr(board, "_remote_for", lambda name: "host")
    monkeypatch.setattr(
        beads_db, "configured",
        lambda n, doc=None: str(tmp_path / ".beads" / "beads.db"),
    )
    (tmp_path / ".beads").mkdir(exist_ok=True)
    view = asyncio_run(board.fleet_view([]))
    assert "error" not in view, "fleet_view bailed on local br being missing"
    assert view["boards"], "the remote board was not drawn"


def test_the_daemon_wires_no_link_when_the_mesh_cannot_cross(tmp_path, monkeypatch):
    """``build_app`` with a mesh that has no peer link wires ``None``.

    ``getattr(..., "peer_http_json", None)`` at the call site is what keeps
    ``build_app`` from raising for a test double that only records messages
    (``tests/test_daemon_window.py``'s ``_MessageSink``). This measures the
    CONTRACT that ``None`` leaves behind rather than the absence of the
    crash: every remote board answers "no relay link to <machine>", which is
    what an operator on a daemon with no relay would see -- not a board that
    silently looks empty and not an AttributeError.
    """
    from claude_launcher.daemon import api as api_mod
    from claude_launcher.daemon.manager import SessionManager

    class NoLinkMesh:
        """A mesh double shaped like the one ``build_app`` receives."""

        def list(self):
            return []

        async def send(self, *args, **kwargs):
            return None

    async def run():
        manager = SessionManager(
            idle_threshold=0.5, scrollback=100, restore_default=False
        )
        board = beads_mod.Board(
            None, root_for=lambda cwd: tmp_path if cwd else None,
            backend=_LocalStub(), remote_for=lambda name: "host",
        )
        app = api_mod.build_app(
            manager, "secret", started_at=0.0, mesh=NoLinkMesh(), beads=board,
        )
        try:
            # What the daemon did with the mesh it was given.
            assert app["beads"]._remote_transport is None
            monkeypatch.setattr(board, "_remote_for", lambda name: "host")
            monkeypatch.setattr(
                beads_db, "configured",
                lambda n, doc=None: str(tmp_path / ".beads" / "beads.db"),
            )
            backend = board.backend_for(tmp_path)
            assert isinstance(backend, beads_mod.RemoteBackend)
            with pytest.raises(beads_mod.RemoteUnavailable) as caught:
                await backend._call("ready", {"limit": 1})
            assert "remote: no relay link to host" in str(caught.value)
            assert backend.unavailable_reason() == "remote: no relay link to host"
        finally:
            await manager.shutdown_all()

    asyncio_run(run())


def test_fleet_view_names_the_layer_that_failed(tmp_path, monkeypatch):
    """The five reasons reach the view, not just the bool."""
    class BrokenLink:
        async def __call__(self, machine, path, body):
            raise RuntimeError("no relay link to host")

    board = beads_mod.Board(
        None, root_for=lambda cwd: tmp_path if cwd else None,
        backend=_LocalStub(), remote_for=lambda name: "host",
        remote_transport=BrokenLink(),
    )
    monkeypatch.setattr(beads_db, "all_remote", lambda doc=None: {"b": "host"})
    monkeypatch.setattr(board, "_remote_for", lambda name: "host")
    monkeypatch.setattr(
        beads_db, "configured",
        lambda n, doc=None: str(tmp_path / ".beads" / "beads.db"),
    )
    (tmp_path / ".beads").mkdir(exist_ok=True)
    view = asyncio_run(board.fleet_view([]))
    entry = view["boards"][0]
    assert entry["error"], "a broken link produced no error"
    assert entry.get("reason"), "the failure layer was not carried"
    # Pinned to the LAYER, not the prefix: `startswith("remote: ")` is true
    # for every one of the five reasons, so it cannot see them collapse -- and
    # the review measured exactly that collapse (401, 404 and no-link all
    # arriving as "no board route"). `reason` carries the layer line and then
    # the detail, so the layer is what is compared here.
    assert entry["reason"].startswith("remote: no relay link to host"), \
        entry["reason"]


def test_fleet_view_separates_the_reasons_the_review_found_collapsed(
        tmp_path, monkeypatch):
    """The three answers the review measured as one line, on the VIEW.

    The message and the layer are different things: a page shows the layer
    and an operator reads the detail from the log. ``startswith("remote: ")``
    would pass with every one of these replaced by the same sentence, so the
    comparison here is equality against each layer's own spelling.
    """
    cases = {
        "unauthorized": beads_relay.wire_reason(
            beads_relay.RelayError("unauthorized", "bd serve answered 401")),
        "not_ready": beads_relay.wire_reason(
            beads_relay.RelayError("not_ready", "bd serve answered 503")),
        "no_route": beads_relay.wire_reason(
            beads_relay.RelayError("no_route", "bd serve answered 404")),
    }
    seen = []
    for reason, message in cases.items():
        class Broken:
            async def __call__(self, machine, path, body, _m=message):
                raise RuntimeError(_m)

        board = beads_mod.Board(
            None, root_for=lambda cwd: tmp_path if cwd else None,
            backend=_LocalStub(), remote_for=lambda name: "host",
            remote_transport=Broken(),
        )
        monkeypatch.setattr(beads_db, "all_remote", lambda doc=None: {"b": "host"})
        monkeypatch.setattr(board, "_remote_for", lambda name: "host")
        monkeypatch.setattr(
            beads_db, "configured",
            lambda n, doc=None: str(tmp_path / ".beads" / "beads.db"),
        )
        (tmp_path / ".beads").mkdir(exist_ok=True)
        view = asyncio_run(board.fleet_view([]))
        seen.append(view["boards"][0]["reason"])
    assert len(set(seen)) == 3, f"the three layers collapsed: {seen}"
    for line, reason in zip(seen, ("unauthorized", "not_ready", "no_route")):
        assert line.startswith(
            beads_relay.reason_text(reason, machine="host", board="b")), line
        # The token is transport. An operator reads this line to decide what
        # to fix, so the encoding must not leak into it.
        assert beads_relay.WIRE_PREFIX not in line, line


def asyncio_run(coro):
    import asyncio
    return asyncio.run(coro)


# --------------------------------------------------------------------------- #
# the registry that makes a board remote (``beads.remote``)
# --------------------------------------------------------------------------- #
def test_a_board_with_no_entry_is_local(home):
    """Absence is the permissive answer: every board today has no entry.

    If this ever defaulted to a machine, every board on every daemon would
    start trying to cross a link it never had.
    """
    assert beads_db.remote_host("shelter-zero") is None
    assert beads_db.all_remote() == {}


def test_setting_a_host_makes_the_board_remote_and_dropping_it_makes_it_local(home):
    assert beads_db.set_remote("shelter-zero", "yusanghyun-D09") == "yusanghyun-D09"
    assert beads_db.remote_host("shelter-zero") == "yusanghyun-D09"
    assert beads_db.all_remote() == {"shelter-zero": "yusanghyun-D09"}
    # The database registry it sits beside is untouched by this one: where a
    # board's file is and whose it is are separate questions.
    assert beads_db.configured("shelter-zero") is None

    beads_db.set_remote("shelter-zero", "")
    assert beads_db.remote_host("shelter-zero") is None
    assert beads_db.all_remote() == {}


def test_dropping_the_last_entry_takes_the_section_with_it(home):
    """An empty ``beads.remote`` block must not be left behind.

    A block with nothing in it reads as "remote access is configured" to
    anything that checks for the key, which is a different claim from "no
    board is remote".
    """
    from claude_launcher import store

    beads_db.set_remote("shelter-zero", "host")
    beads_db.set_remote("shelter-zero", "")
    doc = store.load()
    block = doc.get(beads_db.SECTION) or {}
    assert beads_db.REMOTE_KEY not in block


def test_a_board_name_is_required(home):
    with pytest.raises(beads_db.BoardPathError):
        beads_db.set_remote("  ", "host")


# --------------------------------------------------------------------------- #
# the write gate (claunch-0rz8h)
# --------------------------------------------------------------------------- #
def test_a_write_is_refused_when_only_reading_was_granted(bd):
    """The normal state after this change: readable, not writable.

    The fixture grants ``allow_boards`` and nothing else, so every write must
    be refused. The refusal happens at the ROUTE, before a request is
    composed -- which is what makes it measurable rather than a claim: bd
    never sees it.
    """
    before = len(bd.seen)
    with pytest.raises(beads_relay.BoardRouteNotAllowed) as caught:
        beads_relay.route_for("shelter-zero", operation="create")
    assert caught.value.reason == "refused"
    assert "allow_writes" in str(caught.value), (
        "the refusal must name the key that is shut, or an operator ticks the "
        "wrong one"
    )
    assert len(bd.seen) == before, "a refused write still reached bd"


def test_granting_write_opens_the_write_and_leaves_the_read_alone(bd):
    """The grant is additive: reading keeps working, writing starts working."""
    store.set_allow_writes("relay1", ["shelter-zero"])
    assert beads_relay.route_for("shelter-zero", operation="create").board == \
        "shelter-zero"
    assert beads_relay.route_for("shelter-zero", operation="ready").board == \
        "shelter-zero"
    route = beads_relay.route_for("shelter-zero", operation="create")
    route.request("create", {"title": "t"}, "m")
    assert bd.seen[-1]["method"] == "POST"


def test_a_write_on_a_board_that_is_not_readable_is_refused_at_save_time(home):
    """Write-without-read cannot be CREATED, not merely ignored.

    Silently dropping the name would make a save look successful while the
    tick came back off on the next render, and the operator could not tell
    that from a failed save.
    """
    from claude_launcher import store as st

    st.add_relay("relay1", url="wss://relay.example/", name="host")
    st.set_allow_boards("relay1", ["alpha"])
    with pytest.raises(ValueError) as caught:
        st.set_allow_writes("relay1", ["beta"])
    assert "beta" in str(caught.value)
    assert st.allow_writes("relay1") == []


def test_dropping_a_board_from_the_read_list_drops_its_write(home):
    """Unticking read clears write, in the FILE and not only at the reader.

    A name left behind in ``allow_writes`` grants nothing (every reader
    intersects), but it would be restored silently if the board were later
    made readable again -- a permission nobody re-decided.
    """
    from claude_launcher import store as st

    st.add_relay("relay1", url="wss://relay.example/", name="host")
    st.set_allow_boards("relay1", ["alpha", "beta"])
    st.set_allow_writes("relay1", ["alpha"])
    assert st.allow_writes("relay1") == ["alpha"]
    st.set_allow_boards("relay1", ["beta"])
    assert st.allow_writes("relay1") == []
    row = [r for r in st.relays_config() if r["id"] == "relay1"][0]
    assert "allow_writes" not in row, (
        "the name is still in the file, so re-ticking alpha would restore a "
        f"write grant nobody made: {row}"
    )


def test_a_hand_written_write_entry_that_is_not_readable_is_ignored(home):
    """The subset rule holds for a file edited outside this code too.

    Read through the NORMALIZED row, not only through ``allow_writes()``.
    Three sites intersect (``_normalize_relay``, ``allow_writes``,
    ``allowed_writes``) and a test that goes through the reader alone stays
    green with the normalizer's intersection deleted -- measured: deleting
    only that one leaves this file's values unchanged. The normalizer is the
    site that matters for ``relay_settings.state()``, which reports the row
    straight to the screen without going through ``allow_writes()``, so a
    grant there would be drawn as ticked while every call refused it.
    """
    from claude_launcher import store as st

    st.add_relay("relay1", url="wss://relay.example/", name="host")
    st.set_allow_boards("relay1", ["alpha"])
    st.update(lambda doc: doc["daemon"]["relays"][0].update(
        {"allow_writes": ["alpha", "beta"]}))
    row = [r for r in st.relays_config() if r["id"] == "relay1"][0]
    assert row["allow_writes"] == ["alpha"], (
        "the normalized row still carries 'beta', which this relay does not "
        f"hand out for reading -- the screen would show it as writable: {row}"
    )
    assert st.allow_writes("relay1") == ["alpha"]
    assert st.allowed_writes() == ["alpha"]


def test_removing_a_workspace_drops_its_write_entry(home):
    """The write key dies with the read key when a board leaves the registry."""
    from claude_launcher import store as st

    st.add_relay("relay1", url="wss://relay.example/", name="host")
    st.set_allow_boards("relay1", ["alpha"])
    st.set_allow_writes("relay1", ["alpha"])
    st.drop_board_settings("alpha")
    row = [r for r in st.relays_config() if r["id"] == "relay1"][0]
    assert "allow_writes" not in row
    assert "allow_boards" not in row


def test_the_inbound_route_passes_the_operation_to_the_gate(bd):
    """A peer's ``op`` must reach the gate, or every write is judged by read.

    ``peer_beads_accept`` is what actually receives a peer call; a test of
    ``route_for`` alone would stay green with that call site reverted.
    """
    import asyncio

    mesh = _FakeMesh(links={"yusanghyun-D09": {"token_in": "right",
                                               "token_out": "out"}})
    manager = _manager(mesh)

    async def accept():
        return await manager.peer_beads_accept(
            "gds6", "yusanghyun-D09", "right", "shelter-zero", "create",
            {"title": "t"},
        )

    before = len(bd.seen)
    with pytest.raises(mesh_mod.MeshError) as caught:
        asyncio.run(accept())
    assert "allow_writes" in str(caught.value), (
        "the write was refused for the wrong reason -- the operation did not "
        f"reach the gate: {caught.value}"
    )
    assert len(bd.seen) == before, "a refused write still reached bd"


def test_the_admitted_machine_is_what_lands_on_the_wire(bd):
    """End to end: the actor bd records is the machine the link admitted.

    Not a payload value and not ``route.request``'s argument read in
    isolation -- this drives ``peer_beads_accept``, so the value has crossed
    the hop that carries it. ``test_every_write_carries_an_actor`` would stay
    green if the call site passed nothing and the payload happened to carry a
    string.
    """
    import asyncio

    store.set_allow_writes("relay1", ["shelter-zero"])
    mesh = _FakeMesh(links={"yusanghyun-D09": {"token_in": "right",
                                               "token_out": "out"}})
    manager = _manager(mesh)

    async def accept():
        return await manager.peer_beads_accept(
            "gds6", "yusanghyun-D09", "right", "shelter-zero", "create",
            {"title": "t", "actor": "spoofed-by-the-caller"},
        )

    asyncio.run(accept())
    assert bd.seen[-1]["method"] == "POST"
    assert bd.seen[-1]["body"]["actor"] == "yusanghyun-D09", (
        f"the actor on the wire is {bd.seen[-1]['body'].get('actor')!r} -- "
        "either the call site passed nothing or a caller-supplied value won"
    )


# --------------------------------------------------------------------------- #
# the `claunch-default` → `claunch` move (claunch-k4trz item 4)
# --------------------------------------------------------------------------- #
def test_the_inbox_migration_moves_the_old_allow_entry_to_claunch():
    """Today's exposure is KEPT across the split, under the new name.

    ``claunch-default`` used to be the board that actually went out. The
    split puts the issues on ``claunch`` and turns ``claunch-default`` into a
    repository-external ``inbox`` that must never leave the machine, so the
    entry that carried the exposure has to name ``claunch`` — otherwise the
    split silently cuts a route nobody asked to cut.
    """
    store.add_relay("relay1", url="wss://relay.example/", name="host")
    store.set_allow_boards("relay1", [beads_db.RETIRED_DEFAULT_BOARD, "other"])

    result = store.migrate_inbox_allow()
    assert result["ran"] is True
    assert result["moved"] == ["relay1"]
    boards = store.allow_boards("relay1")
    assert store.DEFAULT_BOARD_TARGET in boards
    assert beads_db.RETIRED_DEFAULT_BOARD not in boards, (
        "the old name still hands out a board that is now local only")
    assert "other" in boards, "the move dropped a board it did not own"
    # `inbox` is NEVER added by the migration.
    assert beads_db.INBOX_BOARD not in boards


def test_a_relay_that_never_had_the_old_board_gains_nothing():
    """The split is not a widening: a relay that handed nothing out still does."""
    store.add_relay("relay1", url="wss://relay.example/", name="host")
    store.set_allow_boards("relay1", ["something-else"])

    result = store.migrate_inbox_allow()
    assert result["moved"] == []
    assert store.allow_boards("relay1") == ["something-else"]


def test_the_inbox_migration_runs_once():
    """An entry the operator removed afterwards stays removed."""
    store.add_relay("relay1", url="wss://relay.example/", name="host")
    store.set_allow_boards("relay1", [beads_db.RETIRED_DEFAULT_BOARD])
    store.migrate_inbox_allow()
    store.set_allow_boards("relay1", [])

    second = store.migrate_inbox_allow()
    assert second["ran"] is False
    assert store.allow_boards("relay1") == []


def test_the_inbox_board_cannot_be_put_in_an_allow_list_at_all():
    """The local-only invariant, enforced where every writer goes through.

    A rule that lived in the settings screen would be a rule somebody
    bypasses with the CLI, a hand edit or a future route. ``inbox`` is a
    board that must never leave the machine, so the REFUSAL is at the one
    storage primitive every write path uses — and it refuses rather than
    quietly dropping the name, because a save that reported success while
    leaving it out would be believed.
    """
    store.add_relay("relay1", url="wss://relay.example/", name="host")

    with pytest.raises(ValueError) as caught:
        store.set_allow_boards("relay1", [beads_db.INBOX_BOARD])
    assert "local only" in str(caught.value)
    assert store.allow_boards("relay1") == []

    # It is not smuggled in alongside a legitimate board either.
    with pytest.raises(ValueError):
        store.set_allow_boards("relay1", ["claunch", beads_db.INBOX_BOARD])
    assert store.allow_boards("relay1") == []


def test_a_hand_edited_file_cannot_hand_out_the_inbox_board_either():
    """The write refuses it; the READ has to too.

    ``set_allow_boards`` refusing the name closes every path that goes through
    it, and a hand-edited config does not. The read is where an invariant has
    to hold for a shape the writer never produced — the same reason
    ``allow_writes`` intersects with ``allow_boards`` on every read rather
    than trusting what was stored.
    """
    store.save({"daemon": {"relays": [{
        "id": "relay1", "name": "host", "url": "wss://relay.example/",
        "allow_boards": [beads_db.INBOX_BOARD, "claunch"],
        "allow_writes": [beads_db.INBOX_BOARD],
    }]}})
    assert beads_db.INBOX_BOARD not in store.allow_boards("relay1")
    assert beads_db.INBOX_BOARD not in store.allowed_boards()
    assert beads_db.INBOX_BOARD not in store.allow_writes("relay1")
    assert "claunch" in store.allowed_boards(), (
        "the filter dropped a legitimate board as well")


def test_the_inbox_board_lives_outside_every_repository_and_is_not_listed_until_pinned():
    """Its root is under the launcher home, and nothing offers it before then.

    ``bd`` walks UP from a directory to find a board, so a board inside a
    checkout would be found by anything running in it. And a row for a board
    whose directory was never created would offer a "set it up" button for
    something nobody asked for.
    """
    root = beads_db.inbox_root()
    assert root == beads_db.boards_home() / beads_db.INBOX_BOARD
    assert ".claude-launcher" in str(root) or "boards" in str(root)

    assert beads_db.inbox_ref(store.load()) is None
    assert not [r for r in beads_db.listing() if r.get("kind") == "inbox"]


ALL_LOCAL_ONLY_SITES = (
    ("store.allow_boards", lambda: store.allow_boards("relay1")),
    ("store.allowed_boards", lambda: store.allowed_boards()),
    ("store.allow_writes", lambda: store.allow_writes("relay1")),
    ("store.allowed_writes", lambda: store.allowed_writes()),
    ("beads_relay.routes(read)",
     lambda: [r.board for r in beads_relay.routes()]),
    ("beads_relay.routes(create)",
     lambda: [r.board for r in beads_relay.routes(operation="create")]),
)


def test_every_place_the_local_only_filter_belongs_refuses_the_inbox_board(
        monkeypatch):
    """ALL the sites in ONE test, so a sixth one cannot be added unfiltered.

    The hole this replaces (claunch-k4trz, found in review) was exactly a
    site nobody had enumerated: ``1364c2d9b`` filtered
    ``allow_boards``/``allowed_boards``/``set_allow_boards``/``allow_writes``
    and missed ``allowed_writes()`` -- the inbound union, which is the one
    that actually decides the write route. Per-site tests all stayed green.
    A test per site has the same failure mode again: whoever adds the next
    reader writes their own test, or none.

    So the sites are a LIST. Adding a reader that hands out boards means
    adding a line here, and the mutation check below fails while any listed
    line is unfiltered. Measured with the guard removed from
    ``allowed_writes``: ``['inbox', 'claunch']``.

    The board has to be PINNED for ``_route_for_name`` to reach the gate, so
    ``configured`` is pointed at a path for it; that is the state this issue
    creates, and the one where the hole mattered.
    """
    store.save({"daemon": {"relays": [{
        "id": "relay1", "name": "host", "url": "wss://relay.example/",
        "allow_boards": [beads_db.INBOX_BOARD, "claunch"],
        "allow_writes": [beads_db.INBOX_BOARD, "claunch"],
    }]}})
    pinned = {"claunch": "/nonexistent/claunch/beads.db",
              beads_db.INBOX_BOARD: str(beads_db.inbox_root()
                                        / ".beads" / "beads.db")}
    real_configured = beads_db.configured
    monkeypatch.setattr(
        beads_db, "configured",
        lambda name, doc=None: (pinned.get(name) or real_configured(name, doc)))

    leaked = [(label, got) for label, got in
              ((label, fn()) for label, fn in ALL_LOCAL_ONLY_SITES)
              if beads_db.INBOX_BOARD in got]
    assert not leaked, (
        "the local-only board leaks out of these sites, all of which have to "
        f"filter it: {leaked}")

    # The WRITER site refuses rather than filters, so it cannot go in the list
    # above -- but it is the fifth of the five this issue's filter belongs in,
    # and a test that enumerated only the readers would not notice it going.
    with pytest.raises(ValueError):
        store.set_allow_boards("relay1", [beads_db.INBOX_BOARD, "claunch"])

    # And the public gate refuses the write, rather than merely not listing
    # it -- refused by the ALLOW gate, not by "no such board", which would
    # mean the pin did not take and this test measured nothing.
    with pytest.raises(beads_relay.BoardRouteNotAllowed):
        beads_relay.route_for(beads_db.INBOX_BOARD, None, "create")

    assert "claunch" in store.allowed_writes(), (
        "the filter dropped a legitimate write grant as well")
    assert "claunch" in [r.board for r in beads_relay.routes(
        operation="create")], "the filter dropped a legitimate write route"


def test_a_skipped_relay_is_not_marked_done(monkeypatch):
    """A skip must be RETRYABLE, or it is a silent permanent hole.

    An environment-only relay has no row, so the move cannot be written for
    it. Stamping "already ran" there would make every later boot skip it for
    ever, and the only trace would be one log line nobody read. The marker
    stays away until a run has nothing to skip.
    """
    store.add_relay("relay1", url="wss://relay.example/", name="host")
    store.set_allow_boards("relay1", [beads_db.RETIRED_DEFAULT_BOARD])

    real = store.relays_config

    def both(doc=None):
        return real(doc) + [{
            "id": "from-env", "url": "wss://env.example/", "name": "env",
            "allow_boards": [beads_db.RETIRED_DEFAULT_BOARD],
        }]

    monkeypatch.setattr(store, "relays_config", both)
    result = store.migrate_inbox_allow()
    assert result["skipped"] == [{"relay": "from-env", "reason": "no_row"}]
    assert store.allow_boards("relay1")[0] == store.DEFAULT_BOARD_TARGET
    assert not str(store.daemon_config().get("beads_inbox_allow_migrated")
                   or "").strip(), (
        "a run with a skipped relay stamped the marker, so the skip is now "
        "permanent")

    # Once the row can be written, a later run completes and THEN marks it.
    monkeypatch.setattr(store, "relays_config", real)
    again = store.migrate_inbox_allow()
    assert again["skipped"] == []
    assert str(store.daemon_config().get("beads_inbox_allow_migrated")
               or "").strip()
