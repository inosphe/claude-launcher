"""The person's favorite mark on a thread (claunch-8aw16.12).

F1 the mark is the person's: ``set_favorite`` as a session is Forbidden,
   owner or guest alike, and the mark is on every view of the thread
   (read, list, guest list, index, history) and survives a new store
F2 the threads page's change stamp moves when a mark is set or cleared,
   including when one thread is unmarked and another marked (same count)
F3 a remote guest thread (no ``threads`` row here) is marked by its id and
   shows the mark in ``remote_guest_threads``; an unknown id is NotFound
F4 every path that deletes a thread takes its mark with it:
   ``delete_thread``, ``delete_owner``, and ``remote_guest_drop`` once the
   last pointer to the id is gone
F5 over HTTP: ``/favorite``·``/unfavorite`` mark for the person, an agent
   actor (header or body ``session``) is 403 and leaves the mark alone, an
   unknown id is 404, and the pane's list cursor ``rev`` moves right after a
   toggle (claunch-8aw16.9)
F6 a closed favorite stays a favorite (user decision d-closed: the
   favorites view includes closed threads)
"""

import pytest

from claude_launcher.threads import store as S

from test_threads_api import run


@pytest.fixture
def st(tmp_path):
    return S.ThreadStore(tmp_path / "threads.sqlite3")


def _favs(st):
    with st._connect() as db:
        return sorted(r[0] for r in db.execute("SELECT thread FROM thread_favorites"))


def test_f1_only_the_person_marks_and_every_view_shows_it(st, tmp_path):
    tid = st.open(S.USER, "s1", "Design", "hi")["thread"]["id"]
    st.invite(S.USER, tid, "s2")
    for actor in ("s1", "s2"):
        with pytest.raises(S.Forbidden):
            st.set_favorite(actor, tid, True)
    assert _favs(st) == []

    res = st.set_favorite(S.USER, tid, True)
    assert res["thread"]["favorite"] is True
    assert st.read(tid)["thread"]["favorite"] is True
    assert st.list("s1")["threads"][0]["favorite"] is True
    assert st.list("s2")["guest_threads"][0]["favorite"] is True
    assert st.index()["threads"][0]["favorite"] is True
    assert st.history()["threads"][0]["favorite"] is True
    assert S.ThreadStore(tmp_path / "threads.sqlite3").get(tid)["favorite"] is True

    # marking twice is the same mark; unmarking clears every view
    st.set_favorite(S.USER, tid, True)
    assert _favs(st) == [tid]
    assert st.set_favorite(S.USER, tid, False)["thread"]["favorite"] is False
    assert st.index()["threads"][0]["favorite"] is False
    assert _favs(st) == []


def test_f2_the_page_stamp_moves_with_the_marks(st):
    a = st.open(S.USER, "s1", "A", "a")["thread"]["id"]
    b = st.open(S.USER, "s1", "B", "b")["thread"]["id"]
    m0 = st.stamp()
    st.set_favorite(S.USER, a, True)
    m1 = st.stamp()
    assert m1 != m0
    assert st.index(since=m1) == {"unchanged": True, "stamp": m1}
    # same number of marks, a different thread: still a change
    st.set_favorite(S.USER, a, False)
    st.set_favorite(S.USER, b, True)
    m2 = st.stamp()
    assert m2 not in (m0, m1)
    assert st.index(since=m1)["threads"]


def test_f3_a_remote_guest_thread_is_marked_by_its_id(st):
    st.remote_guest_put("s2", "pcB", "th-remote", owner="s9", title="Far")
    res = st.set_favorite(S.USER, "th-remote", True)
    assert res == {"thread": {"id": "th-remote", "favorite": True, "remote": True}}
    assert st.remote_guest_threads("s2")[0]["favorite"] is True
    with pytest.raises(S.NotFound):
        st.set_favorite(S.USER, "th-nowhere", True)
    assert _favs(st) == ["th-remote"]


def test_f4_deleting_a_thread_takes_its_mark(st):
    one = st.open(S.USER, "s1", "One", "x")["thread"]["id"]
    st.set_favorite(S.USER, one, True)
    st.delete_thread(one)
    assert _favs(st) == []

    owned = [st.open(S.USER, "s3", f"T{i}", "x")["thread"]["id"] for i in range(2)]
    keep = st.open(S.USER, "s1", "Keep", "x")["thread"]["id"]
    for tid in (*owned, keep):
        st.set_favorite(S.USER, tid, True)
    assert st.delete_owner("s3") == 2
    assert _favs(st) == [keep]

    # the remote mark goes with the last pointer to the thread
    st.remote_guest_put("s2", "pcB", "th-r", owner="s9", title="R")
    st.remote_guest_put("s4", "pcB", "th-r", owner="s9", title="R")
    st.set_favorite(S.USER, "th-r", True)
    assert st.remote_guest_drop("s2", "pcB", "th-r")
    assert "th-r" in _favs(st)
    assert st.remote_guest_drop("s4", "pcB", "th-r")
    assert _favs(st) == [keep]


def test_f6_a_closed_favorite_stays_a_favorite(st):
    tid = st.open(S.USER, "s1", "Done", "x")["thread"]["id"]
    st.set_favorite(S.USER, tid, True)
    st.set_status(S.USER, tid, "closed")
    row = st.index()["threads"][0]
    assert (row["status"], row["favorite"]) == ("closed", True)
    assert st.list("s1", closed=True)["threads"][0]["favorite"] is True


def test_f5_the_routes_are_the_persons_and_move_the_list_cursor(tmp_path):
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "T", "text": "hi"}))["thread"]["id"]
        rev = (await req("GET", "/api/threads?session=s1"))["rev"]

        # an agent is refused, by the actor header or by naming its session
        await req("POST", f"/api/threads/{tid}/favorite", {}, status=403,
                  headers={"X-Claunch-Actor": "agent:s1"})
        await req("POST", f"/api/threads/{tid}/favorite", {"session": "s1"}, status=403)
        assert await req("GET", f"/api/threads?session=s1&since={rev}") == {
            "session": "s1", "rev": rev, "unchanged": True}

        marked = await req("POST", f"/api/threads/{tid}/favorite", {})
        assert marked["thread"]["favorite"] is True
        moved = await req("GET", f"/api/threads?session=s1&since={rev}")
        assert "unchanged" not in moved and moved["rev"] != rev
        assert moved["threads"][0]["favorite"] is True
        assert (await req("GET", "/api/threads/index"))["threads"][0]["favorite"] is True

        cleared = await req("POST", f"/api/threads/{tid}/unfavorite", {})
        assert cleared["thread"]["favorite"] is False
        back = await req("GET", f"/api/threads?session=s1&since={moved['rev']}")
        assert back["rev"] != moved["rev"] and back["threads"][0]["favorite"] is False

        await req("POST", "/api/threads/th-nowhere/favorite", {}, status=404)

    run(tmp_path, scenario)
