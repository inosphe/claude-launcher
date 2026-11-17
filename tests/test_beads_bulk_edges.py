"""The bulk edge read for a board on ``bd`` (claunch-nw6b1, decision A').

``bd list``'s ``dependency_count`` counts ``blocks`` alone, so the ``br``
path's filter -- ask only the rows whose count is non-zero -- loses most of
the edges on bd. Two numbers from the measured board, with their axes
(claunch-nw6b1 body and comment 2026-11-17 09:02Z): the filtered CONTROL
scan answered 133 of the DB's 1,012 edges; counted on the source side, the
filter keeps 138 of the source's 1,016 and loses 878 (86.4%). These tests
pin the replacement: every row is asked, in requests of at most 100 ids,
and a scan that did not finish is never cached.

The production reader is :class:`LocalBackend` talking to the board's
loopback ``bd serve`` (``beads.bd_serve.<board>``); the last section runs it
against a real HTTP server on 127.0.0.1, not a double.
"""
import asyncio
import logging

import pytest

from claude_launcher import cli_beads
from claude_launcher.daemon import beads as beads_mod

TYPES = ("parent-child", "related", "blocks", "discovered-from")


# --------------------------------------------------------------------------- #
# a fake board backend that answers as bd serve does
# --------------------------------------------------------------------------- #
class BdBackend:
    """A board backend with the two bulk reads, answering as bd serve does.

    ``edges`` is ``[(issue_id, depends_on_id, type)]``. ``fail_chunks`` names
    the request numbers (0-based) that fail the way an unreachable server
    does. Over :data:`DEPS_BATCH` ids is refused with bd's own words, the
    way ``GET /v0/beads/dependencies`` refuses it -- so a caller that
    over-fills a request is caught here, not trusted.
    """

    transport = "local"

    def __init__(self, edges, fail_chunks=()):
        self.edges = list(edges)
        self.fail_chunks = set(fail_chunks)
        self.calls = []

    async def dependencies(self, root, ids):
        ids = list(ids)
        self.calls.append(("dependencies", ids))
        if len(ids) > 100:
            raise cli_beads.BeadsError(
                f"at most 100 issue_id values per request, got {len(ids)}")
        n = len(self.requests()) - 1
        if n in self.fail_chunks:
            raise cli_beads.BeadsError("bd serve unreachable")
        asked = set(ids)
        return {
            "items": [
                {"issue_id": a, "depends_on_id": b, "type": t,
                 "created_at": "", "created_by": "", "metadata": {}}
                for a, b, t in self.edges if a in asked
            ],
            "missing": [],
        }

    async def family_row(self, root, issue_id):
        self.calls.append(("get", issue_id))
        return {
            "id": issue_id,
            "dependencies": [
                {"id": b, "title": b, "status": "open", "priority": 2,
                 "dependency_type": t}
                for a, b, t in self.edges if a == issue_id
            ],
            "dependents": [
                {"id": a, "title": a, "status": "closed", "priority": 2,
                 "dependency_type": t}
                for a, b, t in self.edges if b == issue_id
            ],
        }

    def requests(self, op="dependencies"):
        return [p for o, p in self.calls if o == op]


def _board(tmp_path, monkeypatch, backend):
    """A Board whose backend for ``tmp_path`` is ``backend``."""
    board = beads_mod.Board(None, root_for=lambda cwd: tmp_path)
    monkeypatch.setattr(board, "backend_for", lambda root: backend)
    return board


def _rows(n, *, dependency_count=0):
    """``n`` listing rows whose ``dependency_count`` is what ``bd list``
    reports for a board with no ``blocks`` edges: zero on every row."""
    return [{"id": f"x-{i}", "status": "closed" if i % 2 else "open",
             "dependency_count": dependency_count} for i in range(n)]


def _four_type_edges(n):
    """One edge of each type per four rows, stored on the depending side."""
    return [(f"x-{i}", f"x-{(i + 1) % n}", TYPES[i % 4]) for i in range(n)]


# --------------------------------------------------------------------------- #
# Board.edges on the bulk path
# --------------------------------------------------------------------------- #
def test_every_row_is_asked_even_when_dependency_count_says_none(tmp_path, monkeypatch):
    """The defect itself: on bd every non-``blocks`` row reports 0, and the
    br-era filter asked none of them. Every edge of every type comes back."""
    edges = _four_type_edges(250)
    backend = BdBackend(edges)
    board = _board(tmp_path, monkeypatch, backend)

    out = asyncio.run(board.edges(tmp_path, _rows(250)))

    assert len(out) == len(edges)
    got = {(e["from"], e["to"], e["type"]) for e in out}
    assert got == set(edges)
    by_type = {t: sum(1 for e in out if e["type"] == t) for t in TYPES}
    assert all(by_type[t] > 0 for t in TYPES), by_type


def test_closed_rows_are_asked_too(tmp_path, monkeypatch):
    """An edge is stored on the child. A closed child under an open parent
    is drawn only if the closed child's id is in the request."""
    backend = BdBackend([("x-1", "x-0", "parent-child")])
    board = _board(tmp_path, monkeypatch, backend)
    rows = [{"id": "x-0", "status": "open"}, {"id": "x-1", "status": "closed"}]

    out = asyncio.run(board.edges(tmp_path, rows))

    assert out == [{"from": "x-1", "to": "x-0", "type": "parent-child"}]


def test_requests_carry_at_most_a_hundred_ids_and_run_in_order(tmp_path, monkeypatch):
    backend = BdBackend(_four_type_edges(250))
    board = _board(tmp_path, monkeypatch, backend)

    asyncio.run(board.edges(tmp_path, _rows(250)))

    sizes = [len(p) for p in backend.requests()]
    assert sizes == [100, 100, 50]
    flat = [i for p in backend.requests() for i in p]
    assert flat == [f"x-{i}" for i in range(250)]


def test_a_complete_scan_is_cached(tmp_path, monkeypatch):
    backend = BdBackend(_four_type_edges(10))
    board = _board(tmp_path, monkeypatch, backend)

    first = asyncio.run(board.edges(tmp_path, _rows(10)))
    asyncio.run(board.edges(tmp_path, _rows(10)))

    assert len(backend.requests()) == 1
    assert len(first) == 10


def test_a_failed_request_makes_the_scan_incomplete_and_uncached(tmp_path, monkeypatch, caplog):
    """A partial edge set held for DEPS_TTL would draw a wrong graph with
    nothing to say so -- the shape of the defect being fixed."""
    edges = _four_type_edges(250)
    backend = BdBackend(edges, fail_chunks={1})
    board = _board(tmp_path, monkeypatch, backend)

    with caplog.at_level(logging.WARNING, logger=beads_mod.log.name):
        out = asyncio.run(board.edges(tmp_path, _rows(250)))
    assert len(out) == 150, "the chunks that answered are still drawn"
    assert any("incomplete" in r.getMessage() for r in caplog.records)

    backend.fail_chunks = set()
    again = asyncio.run(board.edges(tmp_path, _rows(250)))
    assert len(backend.requests()) == 6, "an incomplete scan must not be cached"
    assert len(again) == 250


def test_reaching_the_request_cap_is_incomplete_not_a_quiet_truncation(tmp_path, monkeypatch, caplog):
    """Rows past the cap would lose their edges exactly as the filter lost
    them; so the cap is logged at warning and the result is not cached."""
    monkeypatch.setattr(beads_mod, "DEPS_REQUEST_LIMIT", 2)
    backend = BdBackend(_four_type_edges(250))
    board = _board(tmp_path, monkeypatch, backend)

    with caplog.at_level(logging.WARNING, logger=beads_mod.log.name):
        out = asyncio.run(board.edges(tmp_path, _rows(250)))
    assert len(backend.requests()) == 2
    assert len(out) == 200
    assert any("not cached" in r.getMessage() for r in caplog.records)

    asyncio.run(board.edges(tmp_path, _rows(250)))
    assert len(backend.requests()) == 4, "a capped scan must not be cached"


def test_the_request_cap_covers_four_thousand_issues():
    assert beads_mod.DEPS_REQUEST_LIMIT * beads_mod.DEPS_BATCH == 4000
    assert beads_mod.DEPS_BATCH == 100


def test_no_request_is_over_what_bd_accepts(tmp_path, monkeypatch):
    """The fake answers 101 ids the way bd does (a refusal). A scan of a
    board that is not a multiple of 100 never trips it."""
    backend = BdBackend(_four_type_edges(301))
    board = _board(tmp_path, monkeypatch, backend)

    out = asyncio.run(board.edges(tmp_path, _rows(301)))

    assert len(out) == 301
    assert max(len(p) for p in backend.requests()) == 100


def test_a_backend_without_the_bulk_read_keeps_the_br_path(tmp_path, monkeypatch):
    """``br`` counts every type in ``dependency_count``, so its filter is
    right for it; a backend that has no ``dependencies`` still goes through
    ``dep list`` for the rows that report edges."""
    asked = []

    class BrBackend:
        transport = "local"

    board = _board(tmp_path, monkeypatch, BrBackend())

    async def fake_br(root, args, **kw):
        asked.append(args)
        return [{"issue_id": args[2], "depends_on_id": "x-0", "type": "related"}]

    monkeypatch.setattr(board, "br", fake_br)
    rows = [{"id": "x-0", "dependency_count": 0},
            {"id": "x-1", "dependency_count": 1}]
    out = asyncio.run(board.edges(tmp_path, rows))
    assert asked == [["dep", "list", "x-1"]]
    assert out == [{"from": "x-1", "to": "x-0", "type": "related"}]


# --------------------------------------------------------------------------- #
# the family walk on the bulk path
# --------------------------------------------------------------------------- #
def test_family_reads_parents_from_dependencies_and_children_from_dependents(tmp_path, monkeypatch):
    """``down`` (the parent) is ``dependencies[]``; ``up`` (the children)
    is ``dependents[]``. A ``related`` neighbour on either side is not
    family, and ``dependents[]`` carries every type."""
    edges = [
        ("p-1", "g-1", "parent-child"),   # p-1's parent is g-1
        ("x-1", "p-1", "parent-child"),   # x-1 is p-1's child
        ("x-2", "p-1", "parent-child"),
        ("x-3", "p-1", "related"),        # depends on p-1, not a child
        ("p-1", "y-1", "blocks"),         # p-1 depends on y-1, not a parent
    ]
    backend = BdBackend(edges)
    board = _board(tmp_path, monkeypatch, backend)

    fam = asyncio.run(board.family(tmp_path, "p-1"))

    assert [a["id"] for a in fam["ancestors"]] == ["g-1"]
    assert sorted(c["id"] for c in fam["children"]) == ["x-1", "x-2"]
    assert backend.requests("get"), "the family is read through family_row"


# --------------------------------------------------------------------------- #
# transport: A' is the local daemon's own bd serve; remote is steps 4-5
# --------------------------------------------------------------------------- #
def test_a_remote_backend_never_takes_the_bulk_path(tmp_path, monkeypatch):
    """A remote backend that grows ``dependencies``/``family_row`` (as steps
    4-5 may) is not routed through them until that check is widened on
    purpose: the scan and the family walk stay on the ``br`` path."""
    backend = BdBackend(_four_type_edges(10))
    backend.transport = "remote"
    board = _board(tmp_path, monkeypatch, backend)
    asked = []

    async def fake_br(root, args, **kw):
        asked.append(args)
        return []

    monkeypatch.setattr(board, "br", fake_br)
    asyncio.run(board.edges(tmp_path, _rows(10, dependency_count=1)))
    asyncio.run(board.family(tmp_path, "x-1"))

    assert backend.calls == [], "a remote backend's bulk reads were called"
    assert ["dep", "list", "x-0"] in asked
    assert any("--direction" in a for a in asked)


# --------------------------------------------------------------------------- #
# br path: "no edges" and "could not read the edges" are no longer one answer
# --------------------------------------------------------------------------- #
def _br_board(tmp_path, monkeypatch, raise_for, exc_type=cli_beads.BeadsError):
    class BrBackend:
        transport = "local"

    board = _board(tmp_path, monkeypatch, BrBackend())
    asked = []

    async def fake_br(root, args, **kw):
        asked.append(args)
        if args[2] in raise_for:
            raise exc_type("read failed")
        return [{"issue_id": args[2], "depends_on_id": "x-0", "type": "related"}]

    monkeypatch.setattr(board, "br", fake_br)
    return board, asked


def test_a_failed_br_edge_read_warns_and_is_not_cached(tmp_path, monkeypatch, caplog):
    board, asked = _br_board(tmp_path, monkeypatch, {"x-2"})
    rows = _rows(4, dependency_count=1)

    with caplog.at_level(logging.WARNING, logger=beads_mod.log.name):
        out = asyncio.run(board.edges(tmp_path, rows))
    assert len(out) == 3
    assert any("could not be read" in r.getMessage() for r in caplog.records)

    asyncio.run(board.edges(tmp_path, rows))
    assert len(asked) == 8, "an incomplete br scan must not be cached"


def test_remote_unsupported_stays_quiet_and_cached(tmp_path, monkeypatch, caplog):
    """A remote board refuses ``dep list`` by design (steps 4-5); that is
    not a failed read, so it neither warns on every page load nor defeats
    the cache."""
    board, asked = _br_board(tmp_path, monkeypatch, {"x-0", "x-1"},
                             beads_mod.RemoteUnsupported)
    rows = _rows(2, dependency_count=1)

    with caplog.at_level(logging.WARNING, logger=beads_mod.log.name):
        asyncio.run(board.edges(tmp_path, rows))
        asyncio.run(board.edges(tmp_path, rows))
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(asked) == 2



# --------------------------------------------------------------------------- #
# LocalBackend against a real loopback HTTP server answering as bd serve does
# --------------------------------------------------------------------------- #
import json as _json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


class _Serve:
    """A loopback server with bd serve's two bulk reads. ``envelope`` picks
    the shape the dependencies answer comes in; ``status`` forces an error
    answer (401 for a serve that wants a token)."""

    def __init__(self, edges, envelope="items", status=200):
        self.edges, self.envelope, self.status = list(edges), envelope, status
        self.paths = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                parts = urlsplit(self.path)
                q = parse_qs(parts.query)
                outer.paths.append((parts.path, q))
                if outer.status != 200:
                    return self._send(outer.status, {"error": "unauthorized"})
                if parts.path == "/v0/beads/dependencies":
                    asked = set(q.get("issue_id", []))
                    if len(q.get("issue_id", [])) > 100:
                        return self._send(400, {"error": "at most 100"})
                    rows = [{"issue_id": a, "depends_on_id": b, "type": t}
                            for a, b, t in outer.edges if a in asked]
                    doc = {"list": rows, "items": {"items": rows, "missing": []},
                           "issues": {"issues": rows}}[outer.envelope]
                    return self._send(200, doc)
                iid = parts.path.rsplit("/", 1)[-1]
                return self._send(200, {
                    "id": iid,
                    "dependencies": [{"id": b, "dependency_type": t}
                                     for a, b, t in outer.edges if a == iid],
                    "dependents": [{"id": a, "dependency_type": t}
                                   for a, b, t in outer.edges if b == iid],
                })

            def _send(self, code, doc):
                body = _json.dumps(doc).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def dep_requests(self):
        return [q for p, q in self.paths if p == "/v0/beads/dependencies"]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _local_board(tmp_path, monkeypatch, url):
    """A Board on its real LocalBackend, whose br must not be reached."""
    board = beads_mod.Board(None, root_for=lambda cwd: tmp_path,
                            bd_serve_for=lambda name: url)
    asked = []

    async def fake_br(root, args, **kw):
        asked.append(args)
        return []

    monkeypatch.setattr(board, "br", fake_br)
    return board, asked


@pytest.mark.parametrize("envelope", ["list", "items", "issues"])
def test_a_configured_local_board_reads_edges_through_bd_serve(tmp_path, monkeypatch, envelope):
    """``beads.bd_serve.<board>`` set: the real LocalBackend takes A', in
    every envelope bd answers with, and ``br`` is never asked."""
    edges = _four_type_edges(150)
    srv = _Serve(edges, envelope=envelope)
    try:
        board, asked = _local_board(tmp_path, monkeypatch, srv.url)
        assert isinstance(board.backend_for(tmp_path), beads_mod.LocalBackend)
        out = asyncio.run(board.edges(tmp_path, _rows(150)))
    finally:
        srv.close()
    assert {(e["from"], e["to"], e["type"]) for e in out} == set(edges)
    assert [len(q["issue_id"]) for q in srv.dep_requests()] == [100, 50]
    assert asked == []


def test_a_configured_local_board_reads_its_family_through_bd_serve(tmp_path, monkeypatch):
    srv = _Serve([("p-1", "g-1", "parent-child"), ("x-1", "p-1", "parent-child"),
                  ("x-3", "p-1", "related")])
    try:
        board, asked = _local_board(tmp_path, monkeypatch, srv.url)
        fam = asyncio.run(board.family(tmp_path, "p-1"))
    finally:
        srv.close()
    assert [a["id"] for a in fam["ancestors"]] == ["g-1"]
    assert [c["id"] for c in fam["children"]] == ["x-1"]
    assert any(q.get("include_dependents") == ["true"] for p, q in srv.paths)
    assert not any("--direction" in a for a in asked)


def test_an_unconfigured_local_board_keeps_the_br_path(tmp_path, monkeypatch):
    board, asked = _local_board(tmp_path, monkeypatch, None)
    assert board._local_bulk_read(tmp_path, "dependencies") is None
    asyncio.run(board.edges(tmp_path, _rows(3, dependency_count=1)))
    assert asked == [["dep", "list", f"x-{i}"] for i in range(3)]


def test_a_serve_that_wants_a_token_is_a_failed_read_not_zero_edges(tmp_path, monkeypatch, caplog):
    """No token is sent (open decision 7). A 401 must be incomplete --
    warned and not cached -- never an empty graph held for DEPS_TTL."""
    srv = _Serve(_four_type_edges(10), status=401)
    try:
        board, _ = _local_board(tmp_path, monkeypatch, srv.url)
        with caplog.at_level(logging.WARNING, logger=beads_mod.log.name):
            out = asyncio.run(board.edges(tmp_path, _rows(10)))
            asyncio.run(board.edges(tmp_path, _rows(10)))
    finally:
        srv.close()
    assert out == []
    assert any("401" in r.getMessage() and "incomplete" in r.getMessage()
               for r in caplog.records)
    assert len(srv.dep_requests()) == 2, "a 401 scan must not be cached"


@pytest.mark.parametrize("url", [
    "http://10.0.0.5:34572", "https://127.0.0.1:34572", "http://example.com",
    "http://user:pw@127.0.0.1:1", "127.0.0.1:34572",
])
def test_a_non_loopback_serve_url_is_refused(url):
    with pytest.raises(cli_beads.BeadsError):
        beads_mod._loopback_base(url)


@pytest.mark.parametrize("url", ["http://127.0.0.1:34572/", "http://localhost:1",
                                 "http://[::1]:2", "http://127.0.0.2:3"])
def test_a_loopback_serve_url_is_accepted(url):
    assert beads_mod._loopback_base(url).startswith("http://")


def test_the_bd_serve_setting_is_read_per_board_and_absent_means_br():
    from claude_launcher import beads_db
    doc = {"beads": {"bd_serve": {"claunch": " http://127.0.0.1:34572 ", "x": ""}}}
    assert beads_db.bd_serve_url("claunch", doc) == "http://127.0.0.1:34572"
    assert beads_db.bd_serve_url("x", doc) is None
    assert beads_db.bd_serve_url("other", doc) is None
    assert beads_db.bd_serve_url("claunch", {}) is None
