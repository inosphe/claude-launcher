"""A session's beads tree (claunch-e8nos): the issues this session and its
descendant sessions hold, plus their ``parent-child`` neighbours, drawn as
one forest for the session's beads tree pane.

Three axes, tested one at a time because each is a different question about
the board: what THIS session holds (``match``), what its children hold (and
that the pane can say which child), and how the two are placed against the
board's hierarchy. The last section is the pane's own wiring — that the
route answers and that the header button, the pane registry and the module
script are all actually there, which no behaviour test can see.

``br`` never runs: :class:`tests.test_beads_daemon.FakeBr` answers the argv
the daemon composes, so these pin what the daemon asks the board for.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from claude_launcher.daemon import beads as beads_mod
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

from test_beads_daemon import BEARER, FakeBr, _register_py_harness, _Sess, _board, _sdef

WEB = Path(__file__).resolve().parent / "web"
STATIC = Path(__file__).resolve().parent.parent / "src" / "claude_launcher" / "web" / "static"


@pytest.fixture
def repo(tmp_path):
    """A directory with a board in it (the db file is all the daemon checks)."""
    root = tmp_path / "repo"
    (root / ".beads").mkdir(parents=True)
    (root / ".beads" / "beads.db").write_bytes(b"")
    return root


class _Manager:
    """Just the two things :meth:`Board.session_tree` asks a manager: the
    subtree's names, and one session by name."""

    def __init__(self, sessions):
        self.sessions = {s.sdef.name: s for s in sessions}

    def descendants(self, name):
        """Breadth-first, like :meth:`SessionManager.descendants`."""
        out, queue, seen = [], [name], {name}
        while queue:
            at = queue.pop(0)
            for s in self.sessions.values():
                n = s.sdef.name
                if s.sdef.parent == at and n not in seen:
                    seen.add(n)
                    out.append(n)
                    queue.append(n)
        return out

    def get(self, name):
        if name not in self.sessions:
            raise KeyError(name)
        return self.sessions[name]


def _tree_sessions(repo):
    """A lead with two children, one of them with a child of its own."""
    return _Manager([
        _Sess(_sdef("lead", repo, issue="a")),
        _Sess(_sdef("kid1", repo, parent="lead", issue="b"), status="busy"),
        _Sess(_sdef("kid2", repo, parent="lead", issue="c")),
        _Sess(_sdef("grand", repo, parent="kid1", issue="d")),
    ])


# --------------------------------------------------------------------------- #
# axis 1: what this session holds
# --------------------------------------------------------------------------- #
def test_the_tree_carries_this_sessions_issues_with_its_via(repo):
    br = FakeBr()
    br.add(id="a", title="mine", assignee="lead", status="in_progress")
    br.add(id="z", title="unrelated", assignee="nobody")
    board = _board(br, repo)

    async def run():
        view = await board.session_tree(_Sess(_sdef("lead", repo, issue="a")),
                                       _Manager([]))
        assert view["error"] is None and view["root"] == str(repo)
        assert view["session"] == "lead" and view["issue"] == "a"
        assert [n["id"] for n in view["nodes"]] == ["a"]
        assert view["nodes"][0]["owner"] == "lead"
        assert view["nodes"][0]["mine"] is True

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# axis 2: what the descendants hold, and who holds it
# --------------------------------------------------------------------------- #
def test_a_child_sessions_issue_is_drawn_and_names_its_owner(repo):
    br = FakeBr()
    br.add(id="a", title="the lead's", assignee="lead")
    br.add(id="b", title="kid1's", assignee="kid1", status="in_progress")
    br.add(id="d", title="grand's", assignee="grand")
    board = _board(br, repo)

    async def run():
        mgr = _tree_sessions(repo)
        view = await board.session_tree(mgr.get("lead"), mgr)
        nodes = {n["id"]: n for n in view["nodes"]}
        assert set(nodes) == {"a", "b", "d"}
        assert nodes["b"]["owner"] == "kid1" and nodes["b"]["mine"] is False
        assert nodes["d"]["owner"] == "grand" and nodes["d"]["mine"] is False
        assert nodes["a"]["mine"] is True
        # The pane lists the sessions it speaks for, so a row's owner chip
        # can be read against a known set rather than a name out of nowhere.
        assert [s["name"] for s in view["sessions"]] == ["lead", "kid1", "kid2", "grand"]
        assert {s["name"]: s["parent"] for s in view["sessions"]}["grand"] == "kid1"

    asyncio.run(run())


def test_the_link_beats_an_assignee_when_two_sessions_could_claim(repo):
    """A session's own linked issue stays its own even when a child is also
    the assignee — the link is what the session was created FOR, so the
    pane must not relabel the lead's issue as its child's."""
    br = FakeBr()
    br.add(id="a", title="the lead's round", assignee="kid1")
    board = _board(br, repo)

    async def run():
        mgr = _tree_sessions(repo)
        view = await board.session_tree(mgr.get("lead"), mgr)
        node = next(n for n in view["nodes"] if n["id"] == "a")
        assert node["owner"] == "lead"
        assert node["mine"] is True

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# axis 3: the parent-child neighbours and the shape they make
# --------------------------------------------------------------------------- #
def test_parent_and_child_neighbours_are_pulled_in_and_indented(repo):
    br = FakeBr()
    br.add(id="epic", title="the epic")
    br.add(id="a", title="the lead's", assignee="lead")
    br.add(id="a1", title="a child of it")
    br.add(id="a1x", title="a grandchild")
    br.link("a", "epic")
    br.link("a1", "a")
    br.link("a1x", "a1")
    board = _board(br, repo)

    async def run():
        view = await board.session_tree(_Sess(_sdef("lead", repo, issue="a")),
                                       _Manager([]))
        order = [n["id"] for n in view["nodes"]]
        depth = {n["id"]: n["depth"] for n in view["nodes"]}
        # The epic is the root; the lead's issue hangs under it, and the
        # child and grandchild below that.
        assert order == ["epic", "a", "a1", "a1x"]
        assert depth == {"epic": 0, "a": 1, "a1": 2, "a1x": 3}
        assert view["truncated"] is False
        assert {n["id"]: n["mine"] for n in view["nodes"]}["epic"] is True
        # An issue no session among those claims still has no owner.
        assert {n["id"]: n["owner"] for n in view["nodes"]}["a1"] is None
        assert [(e["from"], e["to"]) for e in view["edges"]] == [
            ("a", "epic"), ("a1", "a"), ("a1x", "a1"),
        ]

    asyncio.run(run())


def test_a_depth_cap_cuts_the_walk_and_says_so(repo):
    br = FakeBr()
    br.add(id="a", title="the lead's", assignee="lead")
    at = "a"
    for n in range(4):
        nxt = f"n{n}"
        br.add(id=nxt, title=nxt)
        br.link(nxt, at)
        at = nxt
    board = _board(br, repo)

    async def run():
        view = await board.session_tree(_Sess(_sdef("lead", repo, issue="a")),
                                       _Manager([]), depth=1)
        assert [n["id"] for n in view["nodes"]] == ["a", "n0"]
        assert view["truncated"] is True

    asyncio.run(run())


def test_a_node_cap_cuts_the_forest_and_says_so(repo):
    br = FakeBr()
    br.add(id="a", title="the lead's", assignee="lead")
    for n in range(5):
        br.add(id=f"c{n}", title=f"child {n}")
        br.link(f"c{n}", "a")
    board = _board(br, repo)

    async def run():
        view = await board.session_tree(_Sess(_sdef("lead", repo, issue="a")),
                                       _Manager([]), limit=3)
        assert len(view["nodes"]) == 3
        assert view["truncated"] is True
        kept = {n["id"] for n in view["nodes"]}
        # Every edge drawn joins two nodes the tree actually holds.
        for edge in view["edges"]:
            assert edge["from"] in kept and edge["to"] in kept

    asyncio.run(run())


def test_a_cycle_on_the_board_does_not_hang_or_drop_nodes(repo):
    """A hand-edited board can carry a cycle; the pane draws every kept node
    once rather than looping or losing one."""
    br = FakeBr()
    for issue_id in ("a", "b", "c"):
        br.add(id=issue_id, title=issue_id)
    br.issues["a"]["assignee"] = "lead"
    br.link("a", "b")
    br.link("b", "c")
    br.link("c", "a")
    board = _board(br, repo)

    async def run():
        view = await board.session_tree(_Sess(_sdef("lead", repo, issue="a")),
                                       _Manager([]))
        assert sorted(n["id"] for n in view["nodes"]) == ["a", "b", "c"]

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the states a pane has to answer in
# --------------------------------------------------------------------------- #
def test_no_board_and_no_br_answer_with_an_error_not_a_throw(tmp_path):
    br = FakeBr()
    empty = tmp_path / "no-board"
    empty.mkdir()
    board = _board(br, empty)

    async def run():
        view = await board.session_tree(_Sess(_sdef("lead", empty)), _Manager([]))
        assert view["nodes"] == [] and view["error"]

    asyncio.run(run())


def test_a_session_with_no_issues_draws_an_empty_forest(repo):
    br = FakeBr()
    br.add(id="a", title="someone else's", assignee="other")
    board = _board(br, repo)

    async def run():
        view = await board.session_tree(_Sess(_sdef("lead", repo)), _Manager([]))
        assert view["error"] is None
        assert view["nodes"] == [] and view["edges"] == []
        assert view["truncated"] is False

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the route
# --------------------------------------------------------------------------- #
def test_the_tree_route_answers_over_the_real_manager(home, tmp_path, repo):
    _register_py_harness()
    br = FakeBr()
    br.add(id="a", title="the lead's", assignee="s1")
    br.add(id="b", title="the child's", assignee="s2")
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm, beads=board)
        from aiohttp.test_utils import TestClient, TestServer

        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            mgr.create(SessionDef(name="s1", harness="py", cwd=str(repo), issue="a"))
            mgr.create(SessionDef(name="s2", harness="py", cwd=str(repo), parent="s1",
                                  issue="b"))
            resp = await client.get("/api/sessions/s1/beads/tree", headers=BEARER)
            assert resp.status == 200
            doc = await resp.json()
            assert doc["session"] == "s1"
            assert {n["id"]: n["owner"] for n in doc["nodes"]} == {"a": "s1", "b": "s2"}
            assert [s["name"] for s in doc["sessions"]] == ["s1", "s2"]
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the pane's wiring — a route nothing reaches is a route nobody has
# --------------------------------------------------------------------------- #
def test_the_pane_is_reachable_from_the_session_header():
    """The header button, the pane registry entry, the float list, the mount
    branch, the unmount branch and the script tag are six separate places; a
    pane missing any one of them is invisible (or an empty window) with no
    error."""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert 'id="term-beadstreebtn"' in html
    assert '<script src="static/beads-tree-pane.js"></script>' in html
    assert (STATIC / "beads-tree-pane.js").is_file()
    assert 'btn: "term-beadstreebtn", title: "🗂 beads"' in app
    assert '  beadstree: {\n' in app
    assert '"vm", "wrapup", "plan", "chat", "threads", "qa", "both", "briefing", "work",' in app
    assert '"beadstree", "fleet",' in app
    assert '"chat", "qa", "threads", "both", "work", "beadstree", "fleet"]' in app   # pane allow-list
    assert 'if (kind === "beadstree") { globalThis.BeadsTreePane?.mount(body, name); return rec; }' in app
    assert 'if (kind === "beadstree") globalThis.BeadsTreePane?.unmount();' in app
    # The button opens its pane through the header's pane table (claunch-1ltfz.2).
    assert '"term-threadsbtn": "threads", "term-workbtn": "work",' in app
    assert '"term-beadstreebtn": "beadstree",' in app
    assert '$("term-beadstreebtn").addEventListener("click", () => openHeaderPane("term-beadstreebtn", currentName));' in app
    # The header's pane buttons are the sources of its one pane list
    # (claunch-u7mcb.6): the button sits in #term-pane-src, so the list offers
    # it (and the phone's pane row lists it through HEADER_PANES); the bar and
    # its fitter see the panes button only.
    src_at = html.index('<span id="term-pane-src"')
    assert src_at < html.index('id="term-beadstreebtn"') < html.index("</template>", src_at)
    toolbar = (STATIC / "toolbar.js").read_text(encoding="utf-8")
    assert '"term-panesbtn"' in toolbar
    assert '"term-beadstreebtn"' not in toolbar
    # A canvas tile's copy of the button opens a canvas window of the TILE's
    # session (claunch-canvas-implement-lntx1.5): canvas-page.js maps it to
    # the pane kind through the page's own table (app.js HEADER_PANES,
    # claunch-1ltfz.2, read through hooks.panes), and app.js mounts an
    # instance of its own for the name the tile hands over. `7b573f260` removed `TILE_OPENS_SCREEN` because a
    # tile's copy used to open the pane of whichever session `currentName`
    # names; pin that the tile route never goes through the session screen.
    canvas = (STATIC / "canvas-page.js").read_text(encoding="utf-8")
    assert "hooks.openPane(name, sessionName)" in canvas
    assert "TILE_OPENS_SCREEN" not in canvas
    assert 'beadstree: "BeadsTreePane"' in app
    assert "const inst = mod.create();" in app


def test_the_harness_is_registered_so_a_sweep_runs_it():
    topology = (Path(__file__).resolve().parent / "test_web_topology.py").read_text(
        encoding="utf-8")
    assert '"beadstree_check.js",' in topology
    assert (WEB / "beadstree_check.js").is_file()
