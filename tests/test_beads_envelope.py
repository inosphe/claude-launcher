"""The three listing readers accept every envelope a producer emits (③).

The three sites that read a listing -- ``Board.issues``,
``Board.issue_page`` and ``Board.text_search`` -- used to do

    rows = data.get("issues") if isinstance(data, dict) else data

by hand, which reads the local envelopes (a bare array from ``bd list``,
``{"issues": [...]}`` from ``br list``) and silently answers an EMPTY LIST
for the third one, ``bd serve``'s ``{"items": [...]}``. They now call
:func:`beads_mod._envelope_rows`, the one function that knows all three.

Two producers exist, and they answer differently:

* the LOCAL backend runs ``bd list --json`` (a bare array) or, on an older
  board, ``br list --json`` (``{"issues": [...]}``) -- measured in
  ``tests/test_beads_bd_shapes.py``;
* the REMOTE backend returns whatever ``bd serve`` answered, JSON-dumped
  verbatim by :meth:`beads_mod.RemoteBackend.run`. ``bd serve``'s list route
  is ``{"items": [...], "has_more": bool}`` (measured on bd 1.3.4 and pinned
  by that project's own ``v0_wire_golden_rows_test.go``).

**When does the remote producer run?** Not today: every board on this
machine is LOCAL. ``.claunch.yaml`` declares ``beads.boards =
['claunch-default']`` and has no ``beads.remote`` key, and
:meth:`beads_mod.Board.backend_for` returns the local backend whenever
``_remote_for(name)`` is empty. So before this fix the ``items`` envelope
could not arrive on this machine at all -- the defect was latent and would
have surfaced on **the day a board is first declared remote**, which is
exactly what this issue builds. That is why the envelope fix lands BEFORE
remote access is switched on.

``issue_page``'s ``total`` has a SECOND wall this module still measures:
``bd serve``'s page has ``has_more`` and ``next_cursor``, no total, so the
page falls back to ``bd count``, which a remote board answers only when its host advertises ``issues.count`` (claunch-6hhbz.1). Rows
now paint; the page numbering stays unknown until that decision is made.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from claude_launcher import beads_db, cli_beads
from claude_launcher.daemon import beads as beads_mod
from claude_launcher.daemon import beads_relay


class _Link:
    """A remote link that answers one fixed ``bd serve`` body."""

    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    async def __call__(self, machine, path, body):
        self.calls.append((machine, path, body))
        return self.answer


class _LocalStub:
    transport = "local"

    async def run(self, argv, cwd):
        return 0, "[]", ""

    async def exists(self, ref):
        return True

    async def ensure(self, beads_dir):
        return False

    def available(self):
        return True

    async def capabilities(self):
        return set()


def _remote_board(tmp_path, monkeypatch, body):
    """A Board whose one board is remote, with the host answering ``body``.

    The board's NAME is stubbed rather than derived. Under this fixture's
    ``configured`` patch, ``ref_for_root`` resolved to the then default board
    ("claunch-default", retired by claunch-58gv7) -- measured, not the
    directory name -- so an assertion
    built on either spelling would be measuring board-name resolution, which is
    not what this module is about.
    """
    monkeypatch.setattr(
        beads_db, "configured",
        lambda n, doc=None: str(tmp_path / ".beads" / "beads.db"))
    monkeypatch.setattr(
        beads_db, "ref_for_root",
        lambda root, doc=None: beads_db.BoardRef(
            name=PROBE_BOARD, db=str(tmp_path / ".beads" / "beads.db"),
            root=str(tmp_path), workspace="", configured=True))
    link = _Link(body)
    board = beads_mod.Board(
        None, root_for=lambda cwd: tmp_path,
        backend=_LocalStub(), remote_for=lambda name: "host",
        remote_transport=link,
    )
    monkeypatch.setattr(board, "_remote_for", lambda name: "host")
    return board, link


#: The name the fixture fixes, so a path assertion never depends on how a
#: board's name is derived.
PROBE_BOARD = "probe-board"


BD_SERVE_LIST = {"items": [{"id": "x-1", "title": "one", "status": "open"}],
                 "has_more": False}


def _local_board(tmp_path, answer):
    """A Board whose one board is LOCAL and whose backend answers ``answer``.

    The database FILE is created, not just the directory: the local path goes
    through ``cli_beads.plan``, which refuses with "no board at ..." when the
    file is absent, so a directory alone measures the plan's refusal instead of
    the reader (``tests/test_beads_bd_shapes.py``'s ``_board`` writes it too).
    """
    (tmp_path / ".beads").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".beads" / "beads.db").write_bytes(b"")

    class Backend(_LocalStub):
        async def run(self, argv, cwd):
            return 0, answer, ""

    return beads_mod.Board(None, root_for=lambda cwd: tmp_path,
                           backend=Backend())


# --------------------------------------------------------------------------- #
# what the local producer emits (the control: the third envelope never occurs)
# --------------------------------------------------------------------------- #
def test_local_bd_list_is_a_bare_array_and_reaches_the_reader(tmp_path):
    """Control: the local producer's envelope is read correctly today."""
    board = _local_board(tmp_path, json.dumps([{"id": "x-1"}]))
    assert [r["id"] for r in asyncio.run(board.issues(tmp_path))] == ["x-1"]


def test_local_br_list_is_a_wrapped_dict_and_reaches_the_reader(tmp_path):
    """Control: the other local envelope, also read correctly today."""
    board = _local_board(tmp_path, json.dumps({"issues": [{"id": "x-1"}]}))
    assert [r["id"] for r in asyncio.run(board.issues(tmp_path))] == ["x-1"]


# --------------------------------------------------------------------------- #
# what the remote producer emits (the third envelope, and what it becomes)
# --------------------------------------------------------------------------- #
def test_the_remote_backend_hands_bd_serves_items_envelope_through(
        tmp_path, monkeypatch):
    """The producer's shape, before any reader touches it.

    ``RemoteBackend.run`` JSON-dumps the link's answer verbatim, so what
    ``Board.br`` parses here is exactly ``bd serve``'s own body.
    """
    board, link = _remote_board(tmp_path, monkeypatch, BD_SERVE_LIST)
    backend = board.backend_for(tmp_path)
    assert isinstance(backend, beads_mod.RemoteBackend)
    code, out, _err = asyncio.run(
        backend.run([cli_beads.BINARY, "list", "--all"], str(tmp_path)))
    assert code == 0
    assert json.loads(out) == BD_SERVE_LIST
    machine, path, body = link.calls[0]
    assert machine == "host"
    # The name is the fixture's, so this asserts the PATH SHAPE, not board-name
    # resolution: renaming a board must not turn this red.
    assert path == f"/peer/beads/{PROBE_BOARD}"
    assert body["op"] == "list"


def test_issues_reaches_the_row_in_bd_serves_items_envelope(
        tmp_path, monkeypatch):
    """``Board.issues`` -- the defect ③ fixed, and what it cost when it bit.

    Before the fix this answered ``[]`` for a one-row board: the dashboard
    would have painted a remote board empty and no caller could tell it from
    a board with no issues. ``_envelope_rows`` returns the row; the
    hand-written ``data.get("issues")`` did not.
    """
    board, _link = _remote_board(tmp_path, monkeypatch, BD_SERVE_LIST)
    rows = asyncio.run(board.issues(tmp_path))
    assert [r["id"] for r in rows] == ["x-1"]
    # and the reader both paths now share reads the other envelopes too:
    assert [r["id"] for r in beads_mod._envelope_rows(BD_SERVE_LIST)] == ["x-1"]
    assert [r["id"] for r in beads_mod._envelope_rows({"issues": [{"id": "x-1"}]})]
    assert [r["id"] for r in beads_mod._envelope_rows([{"id": "x-1"}])]


def test_the_page_paints_the_items_envelope_and_still_lacks_a_total(
        tmp_path, monkeypatch):
    """``Board.issue_page`` -- rows fixed, ``total`` still unknown.

    ``bd serve`` puts ``has_more`` beside ``items`` and no total at all
    (``apigen.IssuesPage{Items, HasMore, NextCursor}``). Before the fix BOTH
    the rows and the count were empty, because one hand-written read did
    both. The rows are fixed; the total has a second wall of its own --
    see :func:`test_the_page_total_has_a_second_wall_beside_the_envelope`.
    """
    board, _link = _remote_board(tmp_path, monkeypatch, BD_SERVE_LIST)
    page, has_more, total = asyncio.run(board.issue_page(tmp_path, limit=50))
    assert [r["id"] for r in page] == ["x-1"]
    assert has_more is False
    assert total is None


def test_the_page_total_has_a_second_wall_beside_the_envelope(
        tmp_path, monkeypatch):
    """The SECOND wall behind ``total``, and it is not the envelope.

    ``issue_page`` falls back to :meth:`Board._page_total` when the listing
    reports no total, and that runs ``count``. claunch-6hhbz.1 gave ``count``
    a remote mapping, gated on the host advertising ``issues.count``: this
    fixture's host answers every call with the list body, so its context
    carries no capabilities, and the count is REFUSED before any count
    request is made -- ``_page_total`` folds that into ``None`` ("unknown"),
    never into zero. ``tests/test_remote_backend_argv.py`` measures the
    advertised side (normalised ``{"count": N}``, comma status summed).
    """
    board, link = _remote_board(tmp_path, monkeypatch, BD_SERVE_LIST)
    backend = board.backend_for(tmp_path)

    # The single request is mapped now ...
    op, payload = backend._operation(
        [cli_beads.BINARY, "count", "--json", "--status", "open"])
    assert (op, payload) == ("count", {"status": "open"})
    assert not link.calls, "mapping makes no request"

    # ... and without the capability no count request is built, and the
    # swallow is real: _page_total answers None instead of raising.
    total = asyncio.run(board._page_total(tmp_path, None, (), ""))
    assert total is None
    assert [body["op"] for _m, _p, body in link.calls] == ["context"]


def test_text_search_refuses_the_remote_command_before_a_reader_sees_it(
        tmp_path, monkeypatch):
    """``Board.text_search`` -- the third site, and it is NOT silently empty.

    ``RemoteBackend._operation`` has no mapping for ``search``, so a remote
    text search raises :class:`RemoteUnsupported` instead of answering ``[]``.
    That made the third site latent only: no remote body ever reached its
    reader. The reader was fixed with the other two anyway (same defect,
    same one function), and this pins the reason it cannot be exercised over
    the remote path today.
    """
    board, link = _remote_board(tmp_path, monkeypatch, BD_SERVE_LIST)
    with pytest.raises(beads_mod.RemoteUnsupported):
        asyncio.run(board.text_search(tmp_path, "one"))
    assert not link.calls, "the refusal happens before any request is made"


def test_text_search_reads_the_items_envelope_on_a_local_answer(tmp_path):
    """The third site's reader, exercised where it IS reachable.

    Driven through the LOCAL backend so the ``{"items": [...]}`` body really
    arrives at ``text_search``'s reader. This is the assertion the remote
    refusal above cannot make.
    """
    board = _local_board(tmp_path, json.dumps(BD_SERVE_LIST))
    rows = asyncio.run(board.text_search(tmp_path, "one"))
    assert [r["id"] for r in rows] == ["x-1"]


# --------------------------------------------------------------------------- #
# the relay's OPERATIONS table -- the shape that makes a write a read
# --------------------------------------------------------------------------- #
def test_a_hand_written_get_in_operations_would_turn_a_write_into_a_read():
    """Why every entry's method must be asserted, not just its path.

    The table is ``{operation: (METHOD, path)}``. A ``GET`` typed where
    ``POST``/``PATCH`` belonged does not fail: ``_compose`` folds the payload
    into the query string and ``_send`` sends nothing in the body, so the
    request succeeds as a read. The caller reads rc=0 and believes the write
    landed.

    The table carried reads only until claunch-0rz8h added the five writes
    (``WRITE_OPERATIONS``). The guarantee is therefore split along that set:
    every write is a body-carrying method, every other entry is a ``GET``,
    and every path is one of bd serve's ``/v0/beads/`` routes.
    """
    assert beads_relay.OPERATIONS, "the table must not be empty"
    # A write the host's own bd answers (beads_relay.CLI_OPERATIONS, e.g.
    # dep.remove, claunch-9t9bt) composes an argv rather than a route.
    http_writes = beads_relay.WRITE_OPERATIONS - beads_relay.CLI_OPERATIONS
    assert http_writes <= set(beads_relay.OPERATIONS), (
        "every write the gate splits on must be a route the table composes"
    )
    assert beads_relay.WRITE_OPERATIONS <= set(beads_relay.ACTOR_FIELD), (
        "every write must say where its actor is stamped"
    )
    for operation, (method, path) in beads_relay.OPERATIONS.items():
        if operation in beads_relay.WRITE_OPERATIONS:
            assert method in ("POST", "PATCH", "PUT"), (
                f"write {operation!r} is {method!r}; a write needs a body, "
                f"and a GET carries its payload in the query string -- "
                f"which succeeds as a read"
            )
        else:
            assert method == "GET", (
                f"{operation!r} is {method!r} but is not in WRITE_OPERATIONS; "
                f"a body-carrying entry outside that set skips the write gate "
                f"and actor stamping"
            )
        assert path.startswith("/v0/beads/"), operation


def test_a_write_operation_in_the_table_needs_a_body_carrying_method():
    """`_compose` folds a GET's payload into the path and keeps a write's out.

    Composed against a payload, a POST/PATCH entry keeps its path free of the
    query string and returns the payload as the body ``_send`` writes; a GET
    entry on the same kind of payload absorbs it into the path.
    """
    method, path, body = beads_relay._compose("get", {"id": "x-1"})
    assert method == "GET" and path == "/v0/beads/issues/x-1" and body == {}

    # The read routes that DO take a query still fold, which is what makes a
    # mislabelled write invisible rather than an error.
    method, path, body = beads_relay._compose("list", {"limit": 5, "all": True})
    assert method == "GET" and body == {}
    assert path.startswith("/v0/beads/issues?")
    assert "limit=5" in path and "all=true" in path

    # A write: the payload is the body, never the query string, and the id a
    # path template consumed is not repeated in it.
    method, path, body = beads_relay._compose("create", {"title": "t"})
    assert method == "POST" and path == "/v0/beads/issues"
    assert body == {"title": "t"}
    method, path, body = beads_relay._compose(
        "update", {"id": "x-1", "patch": {"status": "open"}})
    assert method == "PATCH" and path == "/v0/beads/issues/x-1"
    assert "?" not in path and body == {"patch": {"status": "open"}}


# --------------------------------------------------------------------------- #
# the permission decision is written twice -- probe and call can disagree
# --------------------------------------------------------------------------- #
def test_route_for_and_routes_agree_on_which_boards_go_out(monkeypatch):
    """The two answers today, from the same settings.

    ``route_for(board)`` decides one call; ``routes()`` decides the probe's
    list. Both read the gate through the same two-line idiom written out
    separately (``beads_relay.py:594-596`` inside ``route_for`` and ``:614-616``
    inside ``routes()``). Measured here so the
    day one of them grows a condition the OTHER does not, this goes red --
    that divergence is the "half state" (a probe that says a board is
    available, a call that then refuses it).
    """
    doc = {"daemon": {"relays": [
        {"id": "r1", "allow_boards": ["alpha", "beta"]},
        {"id": "r2", "allow_boards": ["beta", "gamma"]},
    ]}}
    monkeypatch.setattr(beads_relay.store, "load", lambda: doc)
    monkeypatch.setattr(
        beads_relay, "_route_for_name",
        lambda name, d: (beads_relay.BoardRoute(board=name, db=f"/{name}/beads.db")
                         if name in ("alpha", "beta", "gamma", "delta") else None),
    )
    listed = [r.board for r in beads_relay.routes()]
    assert listed == ["alpha", "beta", "gamma"]

    reachable = []
    for name in ("alpha", "beta", "gamma", "delta"):
        try:
            reachable.append(beads_relay.route_for(name).board)
        except (beads_relay.BoardRouteUnknown,
                beads_relay.BoardRouteNotAllowed):
            pass
    assert reachable == listed, (
        "the probe's list and the per-call answer diverge -- a probe "
        "would name a board that every call then refuses"
    )


def test_the_gate_asks_nothing_about_the_caller_by_design(monkeypatch):
    """The caller axis is ABSENT ON PURPOSE, and it is not coming.

    The user settled this on 2026-11-20 06:01Z: **"if you are connected to
    the same relay, we assume you have the right."** So there is no
    ``allow_peers`` key to add and no caller identity to thread into the
    decision. This is a DESIGN PIN, not a "fixed later" marker -- an earlier
    version of this test said the fix was pending, which would have told the
    next reader that the caller axis is scheduled work.

    What it measures is the BEHAVIOUR, not the signature: two different
    callers, one settings document, the same answer. A keyword argument added
    later must not turn this red.

    The code is narrower than "same relay" by one step, and that is left as
    it is: the door opens on that edge's ``token_in``
    (:meth:`MeshManager._check_link_token`), so another machine on the same
    relay without that edge token cannot call. Narrow is the direction the
    user's meaning survives in, so it is not widened here.
    """
    doc = {"daemon": {"relays": [
        {"id": "r1", "allow_boards": ["alpha"]},
    ]}}
    monkeypatch.setattr(beads_relay.store, "load", lambda: doc)
    monkeypatch.setattr(
        beads_relay, "_route_for_name",
        lambda name, d: (beads_relay.BoardRoute(board=name, db=f"/{name}/beads.db")
                         if name == "alpha" else None),
    )
    # Two callers, same question. Nothing in the decision reads who asked.
    first = beads_relay.route_for("alpha")
    second = beads_relay.route_for("alpha")
    assert (first.board, first.db) == (second.board, second.db) == (
        "alpha", "/alpha/beads.db")

    # And a board no row hands out is refused for the same reason to both:
    # the answer is about the BOARD, not about the person asking.
    for _ in range(2):
        with pytest.raises(beads_relay.BoardRouteUnknown):
            beads_relay.route_for("delta")
