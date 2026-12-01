"""The session list's paging, filters and parent marks (claunch-pxir7.2).

The order of the steps is daemon/session_listing.py's contract: the
state/project/mesh/q scope S decides the parent marks, ``cwd``/``parent``
narrow it afterwards, and only then is it cut into a page. Every expected
value here is a constant of the fixture, never read back from the answer
(TEST NOTE): if one piece of code computed both sides, a wrong filter would
pass.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import api, session_listing
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.session import DeadSession, session_category
from claude_launcher.daemon.session_listing import Query, QueryError, plan
from test_daemon_e2e import _manager

T0 = "2026-11-01T00:00:00+00:00"


def _stamp(minute: int) -> str:
    return f"2026-11-01T{minute // 60:02d}:{minute % 60:02d}:00+00:00"


def fake(name, *, exited=True, out=None, created=T0, archived=False, parent=None,
         project=None, cwd="/w", orphan_of=None, held=False):
    return SimpleNamespace(
        sdef=SimpleNamespace(name=name, parent=parent, project=project, cwd=cwd,
                             orphan_of=orphan_of),
        exited=exited, last_output_at=out, created_at=created,
        archived_at=T0 if archived else None, held_at=T0 if held else None,
        delayed_at=None, failed_at=None, paused_at=None,
    )


def run_plan(rows, *, state="current", project="", query=None, work_cwd=None):
    def in_state(s):
        if state == "current":
            return not s.archived_at
        if state == "active":
            return not s.exited
        return True

    def in_project(s):
        return not project or (s.sdef.project or "") == project

    pool = [s for s in rows if in_project(s) and session_listing.name_matches(
        s.sdef.name, (query or Query()).q)]
    return plan(every={s.sdef.name: s for s in rows}, pool=pool, in_state=in_state,
                in_project=in_project, category=session_category,
                query=query or Query(), work_cwd=work_cwd or (lambda s: None))


def pages(rows, limit, **kw):
    """Every page of a paged read, following next_cursor."""
    out, cursor = [], None
    while True:
        got = run_plan(rows, query=Query(limit=limit, cursor=cursor), **kw)
        out.append(got)
        if not got.next_cursor:
            return out
        cursor = session_listing.decode_cursor(got.next_cursor)


# --------------------------------------------------------------------------- #
# pure: the plan of one read
# --------------------------------------------------------------------------- #
def test_two_pages_give_each_row_the_parent_state_of_the_unpaged_read():
    rows = [
        fake("old", archived=True),
        fake("gone-kid", parent="ghost", out=_stamp(9)),
        fake("arch-kid", parent="old", out=_stamp(8)),
        fake("lead", out=_stamp(7)),
        fake("w1", parent="lead", out=_stamp(1)),
        fake("w2", parent="lead", out=_stamp(2)),
        fake("solo", out=_stamp(3)),
    ]
    whole = run_plan(rows).marks
    paged = {}
    for got in pages(rows, 3):
        for s in got.page:
            m = got.marks.get(s.sdef.name, {})
            paged[s.sdef.name] = {k: m[k] for k in ("parent_not_listed", "parent_state") if k in m}
    expected = {
        "gone-kid": {"parent_not_listed": "ghost", "parent_state": "removed"},
        "arch-kid": {"parent_not_listed": "old", "parent_state": "archived"},
    }
    assert {k: v for k, v in paged.items() if v} == expected
    assert {k: {kk: vv for kk, vv in v.items() if kk != "parent_off_page"}
            for k, v in whole.items()} == expected


def test_a_child_whose_parent_is_on_another_page_is_marked_off_page():
    rows = [fake("lead", out=_stamp(1)), fake("w1", parent="lead", out=_stamp(9))]
    first = run_plan(rows, query=Query(limit=1))
    assert [s.sdef.name for s in first.page] == ["w1"]
    assert first.marks["w1"] == {"parent_off_page": True}


def test_a_live_row_that_never_printed_is_on_the_first_page():
    rows = [fake(f"x{i:02d}", out=_stamp(100 + i)) for i in range(60)]
    rows.append(fake("quiet", exited=False, out=None, created="2026-01-01T00:00:00+00:00"))
    first = run_plan(rows, query=Query(limit=50))
    names = [s.sdef.name for s in first.page]
    assert len(names) == 50
    assert names[0] == "quiet"
    assert first.total == 61


def test_rows_with_one_stamp_split_over_pages_without_a_duplicate():
    rows = [fake(f"t{i}", exited=False, out=_stamp(5)) for i in range(7)]
    got = pages(rows, 4)
    assert [len(p.page) for p in got] == [4, 3]
    names = [s.sdef.name for p in got for s in p.page]
    assert sorted(names) == [f"t{i}" for i in range(7)]


def test_total_plus_the_counts_left_out_is_the_unfiltered_size():
    rows = ([fake(f"a{i}", archived=True) for i in range(3)]
            + [fake(f"c{i}", out=_stamp(i)) for i in range(7)])
    got = run_plan(rows, state="current")
    assert got.total == 7
    assert got.counts["archived"] == 3
    assert got.counts["current"] == 7
    assert got.total + got.counts["archived"] == 10


def test_project_and_cwd_split_the_parent_marks_between_them():
    """?project= puts the parent out of scope (a reason exists for it);
    ?cwd= keeps it in scope and only off this answer. Moving ?cwd= into the
    scope would turn the second case into a parent_not_listed with no reason."""
    other_project = [fake("lead", project="A", cwd="/a", out=_stamp(1)),
                     fake("w1", parent="lead", project="B", cwd="/a", out=_stamp(2))]
    got = run_plan(other_project, project="B")
    assert got.marks["w1"] == {"parent_not_listed": "lead", "parent_state": "other-project"}

    other_cwd = [fake("lead", project="A", cwd="/a", out=_stamp(1)),
                 fake("w1", parent="lead", project="A", cwd="/b", out=_stamp(2))]
    got = run_plan(other_cwd, query=Query(cwd="/b"))
    assert [s.sdef.name for s in got.page] == ["w1"]
    assert got.marks["w1"] == {"parent_off_page": True}


def test_a_session_that_only_works_in_the_directory_is_in_the_cwd_answer():
    """claunch-4zc51.1.2: a session started at the main checkout that moved
    into a worktree is that worktree's, by its work_cwd."""
    rows = [fake("mover", cwd="/main", exited=False, out=_stamp(1)),
            fake("stayer", cwd="/main", out=_stamp(2))]
    got = run_plan(rows, query=Query(cwd="/wt"),
                   work_cwd=lambda s: "/wt" if s.sdef.name == "mover" else None)
    assert [s.sdef.name for s in got.page] == ["mover"]
    assert got.total == 1


def test_the_cwd_answer_counts_that_directory_only():
    rows = ([fake(f"in{i}", cwd="/x", out=_stamp(i)) for i in range(4)]
            + [fake("in-arch", cwd="/x", archived=True)]
            + [fake(f"out{i}", cwd="/y", out=_stamp(i)) for i in range(5)])
    got = run_plan(rows, query=Query(cwd="/x", limit=50))
    assert got.total == 4
    assert len(got.page) == 4
    assert got.counts["archived"] == 1


def test_the_parent_filter_does_not_mark_its_own_children_off_page():
    rows = [fake("lead", out=_stamp(1)), fake("w1", parent="lead", out=_stamp(2)),
            fake("w2", parent="lead", out=_stamp(3)), fake("other", out=_stamp(4))]
    got = run_plan(rows, query=Query(parent="lead"))
    assert sorted(s.sdef.name for s in got.page) == ["w1", "w2"]
    assert got.marks == {}


def test_a_parent_left_out_by_the_name_search_is_filtered():
    rows = [fake("lead", out=_stamp(1)), fake("lead-w1", parent="lead", out=_stamp(2)),
            fake("zz", parent="lead", out=_stamp(3))]
    got = run_plan(rows, query=Query(q="zz"))
    assert got.marks["zz"] == {"parent_not_listed": "lead", "parent_state": "filtered"}


def test_an_exited_parent_outside_an_active_read_is_exited():
    rows = [fake("lead", exited=True), fake("w1", parent="lead", exited=False, out=_stamp(1))]
    got = run_plan(rows, state="active")
    assert got.marks["w1"] == {"parent_not_listed": "lead", "parent_state": "exited"}


def test_limit_zero_answers_counts_and_no_rows():
    rows = [fake(f"c{i}", out=_stamp(i)) for i in range(3)]
    got = run_plan(rows, query=Query(limit=0))
    assert got.page == [] and got.total == 3 and got.next_cursor is None


@pytest.mark.parametrize("query, why", [
    ({"cursor": session_listing.encode_cursor((0, T0, "a"))}, "cursor needs limit"),
    ({"limit": "-1"}, "invalid limit"),
    ({"limit": "x"}, "invalid limit"),
    ({"limit": "5", "cursor": "%%%"}, "invalid cursor"),
    ({"fields": "everything"}, "unknown fields preset"),
])
def test_queries_the_route_refuses(query, why):
    with pytest.raises(QueryError, match=why):
        Query.parse(query)


# --------------------------------------------------------------------------- #
# the route
# --------------------------------------------------------------------------- #
def _dead(mgr, name, **kw):
    sdef_kw = {k: kw.pop(k) for k in ("parent", "project", "cwd") if k in kw}
    sdef_kw.setdefault("cwd", "/w")
    mgr._sessions[name] = DeadSession(SessionDef(name=name, harness="claude", **sdef_kw),
                                      exit_code=0, **kw)


def _serve(mgr, body):
    async def run():
        app = build_app(mgr, "sekrit", started_at=0.0)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            async def get(path):
                response = await client.get(path, headers={"Authorization": "Bearer sekrit"})
                return response.status, await response.json()
            return await body(get)
        finally:
            await client.close()
    return asyncio.run(run())


def test_the_live_rail_leaves_ended_rows_out_and_the_ended_page_returns_them(home):
    """The rail's poll leaves exited rows out; a list without ``view`` does
    not (claunch-9d4ll).

    ``view=rail&state=current`` answers live rows only -- building hundreds of
    ended rows' readings every poll was most of the list's cost. The same rows
    come back from ``state=ended``, a cursor page at a time. ``counts`` keeps
    counting them (the rail draws "N exited" off it), and every other state
    word, and the list that names no view, keep their old meaning.
    """
    mgr = _manager()
    for i in range(60):
        _dead(mgr, f"s{i:02d}", created_at=_stamp(i), last_output_at=_stamp(i))

    async def body(get):
        # The rail poll: no ended rows, but the counts still see them.
        status, rail = await get("/api/sessions?view=rail&state=current")
        assert status == 200
        assert rail["sessions"] == []
        assert rail["total"] == 0
        assert rail["counts"]["killed"] == 60
        assert rail["counts"]["current"] == 60

        # The ended page: the same rows, a cursor at a time.
        seen, cursor, pages = [], None, 0
        while True:
            path = "/api/sessions?view=rail&state=ended&limit=25"
            if cursor:
                path += f"&cursor={cursor}"
            status, page = await get(path)
            assert status == 200 and page["total"] == 60
            seen += [r["name"] for r in page["sessions"]]
            pages += 1
            cursor = page.get("next_cursor")
            if not cursor:
                break
        assert pages == 3 and len(set(seen)) == 60

        # An explicit state keeps its old answer; so does a list with no view.
        status, whole = await get("/api/sessions?view=rail&state=all")
        assert len(whole["sessions"]) == 60
        status, plain = await get("/api/sessions?state=current")
        assert len(plain["sessions"]) == 60 and plain["total"] == 60

        # Paging on the plain list is unchanged.
        status, first = await get("/api/sessions?limit=50")
        assert len(first["sessions"]) == 50 and first["total"] == 60
        assert first["sessions"][0]["name"] == "s59"
        status, second = await get(f"/api/sessions?limit=50&cursor={first['next_cursor']}")
        assert len(second["sessions"]) == 10 and second["next_cursor"] is None
        status, none = await get("/api/sessions?limit=0")
        assert none["sessions"] == [] and none["total"] == 60 and none["next_cursor"] is None
        status, err = await get(f"/api/sessions?view=rail&state=ended&cursor={first['next_cursor']}")
        assert status == 400
    _serve(mgr, body)


def test_the_default_read_leaves_archived_rows_out(home):
    """A bare ``GET /api/sessions`` answers ``state=current``, not ``all``.

    Every in-tree caller names its state now
    (``tests/test_session_list_state_calls.py`` holds their table), so what
    this default decides is the answer a caller that leaves ``state`` out
    gets -- and such a caller would silently read a smaller set than it
    meant, with the missing rows showing up as a session absent from a screen
    and nothing failing. This pins that contract; moving the default back to
    ``all`` has to go red here (claunch-0ephi.9).
    """
    mgr = _manager()
    _dead(mgr, "over", archived_at=T0)
    _dead(mgr, "kept")

    async def body(get):
        status, bare = await get("/api/sessions")
        assert status == 200
        assert [r["name"] for r in bare["sessions"]] == ["kept"]
        assert bare["total"] == 1 and bare["counts"]["archived"] == 1
        status, every = await get("/api/sessions?state=all")
        assert {r["name"] for r in every["sessions"]} == {"over", "kept"}
        assert every["total"] == 2
    _serve(mgr, body)


def test_the_worktree_preset_answers_its_fields_only(home):
    mgr = _manager()
    _dead(mgr, "a", archived_at=T0)
    _dead(mgr, "b")

    async def body(get):
        status, doc = await get("/api/sessions?fields=worktree&state=all")
        assert status == 200
        assert [sorted(r) for r in doc["sessions"]] == [
            sorted(session_listing.FIELD_PRESETS["worktree"])] * 2
        status, _ = await get("/api/sessions?fields=nope")
        assert status == 400
    _serve(mgr, body)


def test_the_route_marks_parents_and_counts_per_state(home):
    mgr = _manager()
    _dead(mgr, "old", archived_at=T0, project="claunch")
    _dead(mgr, "kid", parent="old", project="claunch", last_output_at=_stamp(3))
    _dead(mgr, "far", project="elsewhere")
    _dead(mgr, "near", parent="far", project="claunch", last_output_at=_stamp(2))
    _dead(mgr, "a1", archived_at=T0, project="claunch")

    async def body(get):
        status, doc = await get("/api/sessions?state=current&project=claunch&limit=50")
        rows = {r["name"]: r for r in doc["sessions"]}
        assert sorted(rows) == ["kid", "near"]
        assert (rows["kid"]["parent_not_listed"], rows["kid"]["parent_state"]) == ("old", "archived")
        assert (rows["near"]["parent_not_listed"], rows["near"]["parent_state"]) == (
            "far", "other-project")
        assert doc["total"] == 2 and doc["counts"]["archived"] == 2
        # the rail sends no mesh or name filter, so "filtered" never reaches it
        # (state=all: the rail's own poll leaves ended rows out now, and this
        # check is about the marks, claunch-9d4ll)
        status, rail = await get("/api/sessions?view=rail&state=all")
        states = {r.get("parent_state") for r in rail["sessions"]}
        assert states <= {None, "archived", "exited", "removed"}
    _serve(mgr, body)


def test_the_route_answers_several_projects_in_one_read(home):
    """``?project=`` repeated answers the union of those projects
    (claunch-k5m1o).

    A screen that draws one list from two projects asked twice before this,
    and the daemon assembled the rail once per call. The repeated argument is
    the one request: rows carry their own ``project``, so the caller merges
    nothing. One value answers what it always did, an unknown value answers
    nothing, and a comma is part of a project name rather than a separator.
    """
    mgr = _manager()
    _dead(mgr, "a", project="claunch", last_output_at=_stamp(2))
    _dead(mgr, "b", project="default", last_output_at=_stamp(1))
    _dead(mgr, "c", project="elsewhere", last_output_at=_stamp(3))

    async def body(get):
        status, both = await get(
            "/api/sessions?state=current&project=claunch&project=default&limit=50")
        assert status == 200
        assert [r["name"] for r in both["sessions"]] == ["a", "b"]
        assert {r["name"]: r["project"] for r in both["sessions"]} == {
            "a": "claunch", "b": "default"}
        assert both["total"] == 2

        # one value is still the old answer
        status, one = await get("/api/sessions?state=current&project=claunch&limit=50")
        assert [r["name"] for r in one["sessions"]] == ["a"]

        # an unknown project narrows rather than widening the read
        status, unknown = await get(
            "/api/sessions?state=current&project=claunch&project=nope&limit=50")
        assert [r["name"] for r in unknown["sessions"]] == ["a"]

        # a comma is part of the name, not a separator between two
        status, comma = await get(
            "/api/sessions?state=current&project=claunch,default&limit=50")
        assert comma["sessions"] == []
        assert comma["total"] == 0

        # the rail view takes the same repeated argument (state=all keeps the
        # exited fixture rows: the rail's own poll leaves them out)
        status, rail = await get(
            "/api/sessions?view=rail&state=all&project=claunch&project=default")
        assert status == 200
        assert [r["name"] for r in rail["sessions"]] == ["a", "b"]
    _serve(mgr, body)


def test_the_route_cwd_filter_keeps_a_session_that_moved_there(home, monkeypatch):
    mgr = _manager()
    _dead(mgr, "mover", cwd="/main", last_output_at=_stamp(1))
    _dead(mgr, "stayer", cwd="/main", last_output_at=_stamp(2))
    monkeypatch.setattr(api.work_checkout, "of",
                        lambda sdef, infer=True: "/wt" if sdef.name == "mover" else None)

    async def body(get):
        status, doc = await get("/api/sessions?cwd=/wt&limit=50")
        assert [r["name"] for r in doc["sessions"]] == ["mover"]
        assert doc["total"] == 1
    _serve(mgr, body)


def test_the_rail_poll_sends_no_mesh_or_name_filter():
    """railOrphanOf treats ``filtered`` as no orphan; the rail must also never
    ask for a read that could produce it."""
    from pathlib import Path

    text = (Path(api.__file__).parents[1] / "web/static/app.js").read_text(encoding="utf-8")
    assert "`/api/sessions?view=rail&state=${encodeURIComponent(state)}`" in text
