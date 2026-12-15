"""Session threads store (threads/store.py, claunch-doj98).

T1 a thread opened with text holds that message; the thread survives a new
   store on the same file
T2 the user writes in any session's threads, a session only in its own
T3 the agent's read position: user messages past it are unread; reading or
   replying as the owner moves it, reading as anyone else does not
T4 posting to a closed thread reopens it
T5 list orders open before closed and reports open/agent_seq; rail counts
   per session
T6 bad input: empty title/text, unknown thread, too many open threads
T7 read pages with after/limit; an answer with messages left carries
   ``next``, the id the next page starts after (claunch-trh9f.16)
T8 history: every session's threads, newest activity first, paged, filtered
   by session and status, each with its last messages (claunch-8k02k)
T9 images on a message, from the user (claunch-shl2r) or the agent
   (claunch-euaz6); an images-only reply still has a notice line
T10 guests (claunch-p9wes): the user or the owner invites a session into a
   thread; the guest writes there (author guest) and nothing more; it is
   listed apart in the guest's list; a v5 database is rebuilt to v6
T12 the change stamp (claunch-8vofx): it moves on every change the threads
   page shows and not on a read; index and history given it back as
   ``since`` answer only ``unchanged``
T13 mentions (claunch-p9wes.1.1): the ``@``-tokens of a body, in order and
   once each; an address is not one, and a trailing dot does not spoil one
T14 a forked thread (claunch-uaxp8): ``open(guest=...)`` writes the owner's
   thread and the origin's guest seat in one write, and ``delete_thread``
   takes back exactly the thread named when the fork is refused
T15 a resend appends ``data.resent_at`` and a revert sets
   ``data.reverted_at`` once (claunch-tpbqz); both refuse a message that
   is not the user's
T16 the user withdraws an unanswered ask -- cancel or rediscuss -- instead of
   answering it (claunch-c6wtt); a withdrawn ask is settled for the open-ask
   bound, cannot be answered, and no gate can be withdrawn
"""

import itertools
import re
import sqlite3
import time

import pytest

from claude_launcher.threads import store as S


@pytest.fixture
def st(tmp_path):
    return S.ThreadStore(tmp_path / "threads.sqlite3")


def test_t1_open_with_text_persists(st, tmp_path):
    res = st.open(S.USER, "s1", " Deploy plan ", "first\r\nline")
    t = res["thread"]
    assert t["id"].startswith("th-") and t["title"] == "Deploy plan"
    assert t["session"] == "s1" and t["status"] == "open" and t["opened_by"] == "user"
    assert res["message"]["body"] == "first\nline" and res["message"]["author"] == "user"
    again = S.ThreadStore(tmp_path / "threads.sqlite3").read(t["id"])
    assert [m["body"] for m in again["messages"]] == ["first\nline"]
    assert again["thread"]["last_seq"] == res["message"]["seq"]
    bare = st.open(S.USER, "s1", "no text yet")
    assert bare["message"] is None and bare["thread"]["last"] is None


def test_t2_who_may_write(st):
    tid = st.open("s1", "s1", "mine")["thread"]["id"]
    assert st.open(S.USER, "s2", "for s2")["thread"]["opened_by"] == "user"
    with pytest.raises(S.Forbidden):
        st.open("s1", "s2", "not mine")
    with pytest.raises(S.Forbidden):
        st.post("s2", tid, "hi")
    with pytest.raises(S.Forbidden):
        st.set_status("s2", tid, "closed")
    with pytest.raises(S.Forbidden):
        st.rename("s2", tid, "x")
    assert st.post(S.USER, tid, "user here")["message"]["author"] == "user"
    assert st.post("s1", tid, "agent here")["message"]["author"] == "agent"
    assert st.rename("s1", tid, "renamed")["thread"]["title"] == "renamed"


def test_t3_agent_read_position(st):
    tid = st.open(S.USER, "s1", "q", "one")["thread"]["id"]
    st.post(S.USER, tid, "two")
    assert st.list("s1")["threads"][0]["agent_unread"] == 2
    st.read(tid, reader="s2")            # someone else reading moves nothing
    st.read(tid)                         # nor does the user
    assert st.list("s1")["threads"][0]["agent_unread"] == 2
    out = st.read(tid, reader="s1")
    assert out["thread"]["agent_unread"] == 0
    st.post(S.USER, tid, "three")
    assert st.list("s1")["threads"][0]["agent_unread"] == 1
    st.post("s1", tid, "answer")         # replying is having read
    assert st.list("s1")["threads"][0]["agent_unread"] == 0


def test_t4_post_reopens_a_closed_thread(st):
    tid = st.open("s1", "s1", "topic", "hello")["thread"]["id"]
    assert st.set_status(S.USER, tid, "closed")["thread"]["status"] == "closed"
    res = st.post(S.USER, tid, "one more thing")
    assert res["reopened"] is True and res["thread"]["status"] == "open"
    assert st.post("s1", tid, "ok")["reopened"] is False
    with pytest.raises(S.ThreadError):
        st.set_status("s1", tid, "archived")


def test_t5_list_and_rail(st):
    a = st.open(S.USER, "s1", "a", "x")["thread"]["id"]
    b = st.open(S.USER, "s1", "b")["thread"]["id"]
    st.open(S.USER, "s2", "c")
    st.set_status(S.USER, a, "closed")
    listed = st.list("s1")
    assert [t["id"] for t in listed["threads"]] == [b, a]
    assert listed["open"] == 1 and listed["agent_seq"] == 0
    assert [t["id"] for t in st.list("s1", closed=False)["threads"]] == [b]
    reply = st.post("s1", b, "agent answer")["message"]
    rail = st.rail()["sessions"]
    assert rail["s1"]["open"] == 1 and rail["s1"]["agent_seq"] == reply["seq"]   # a stays closed
    assert rail["s2"] == {"open": 1, "agent_seq": 0, "replies": []}
    assert st.list("s1")["agent_seq"] == reply["seq"]


def test_t5b_rail_replies(st):
    """The rail carries each session's last agent replies, oldest first, so
    the dashboard can announce them as notices (claunch-gfv7l)."""
    a = st.open(S.USER, "s1", "deploy plan", "how?")["thread"]["id"]
    b = st.open(S.USER, "s1", "flaky test")["thread"]["id"]
    st.open(S.USER, "s2", "other")
    st.post(S.USER, a, "user words are not replies")
    first = st.post("s1", a, "\n  first line of the answer  \nsecond line")["message"]
    second = st.post("s1", b, "x" * 400)["message"]
    replies = st.rail()["sessions"]["s1"]["replies"]
    assert [r["seq"] for r in replies] == [first["seq"], second["seq"]]
    assert replies[0] == {"seq": first["seq"], "thread": a, "title": "deploy plan",
                          "excerpt": "first line of the answer", "at": first["at"], "notify": True}
    assert replies[1]["thread"] == b and replies[1]["title"] == "flaky test"
    assert len(replies[1]["excerpt"]) == S.RAIL_EXCERPT and replies[1]["excerpt"].endswith("\u2026")
    assert st.rail()["sessions"]["s2"]["replies"] == []
    # Only the newest RAIL_REPLIES per session are kept, and a rename shows.
    seqs = [st.post("s1", a, f"r{i}")["message"]["seq"] for i in range(S.RAIL_REPLIES + 2)]
    st.rename(S.USER, a, "deploy plan v2")
    replies = st.rail()["sessions"]["s1"]["replies"]
    assert [r["seq"] for r in replies] == seqs[-S.RAIL_REPLIES:]
    assert {r["title"] for r in replies} == {"deploy plan v2"}
    # An agent opening a thread with a first message is a reply too.
    opened = st.open("s2", "s2", "agent topic", "I opened this")["message"]
    assert [r["seq"] for r in st.rail()["sessions"]["s2"]["replies"]] == [opened["seq"]]


def test_t6_bad_input(st):
    with pytest.raises(S.ThreadError, match="title"):
        st.open(S.USER, "s1", "x" * (S.MAX_TITLE + 1))
    with pytest.raises(S.ThreadError, match="session"):
        st.open(S.USER, "", "t")
    tid = st.open(S.USER, "s1", "t")["thread"]["id"]
    with pytest.raises(S.ThreadError, match="text"):
        st.post(S.USER, tid, "   ")
    with pytest.raises(S.ThreadError, match="string"):
        st.post(S.USER, tid, 5)
    with pytest.raises(S.NotFound):
        st.post(S.USER, "th-nope", "x")
    with pytest.raises(S.NotFound):
        st.read("th-nope")
    for i in range(S.MAX_OPEN_PER_SESSION - 1):
        st.open(S.USER, "s1", f"t{i}")
    with pytest.raises(S.Conflict):
        st.open(S.USER, "s1", "one too many")


def test_t6b_blank_title_takes_the_next_default_name(st):
    """claunch-bvbmi: a thread opened without a title is ``Thread #N``, N
    counting the session's threads (closed ones too) and skipping a title
    already taken; the first message stays optional."""
    first = st.open(S.USER, "s1", "  ")
    assert first["thread"]["title"] == "Thread #1" and first["message"] is None
    assert st.read(first["thread"]["id"])["messages"] == []
    st.set_status(S.USER, first["thread"]["id"], "closed")
    assert st.open(S.USER, "s1", None)["thread"]["title"] == "Thread #2"
    st.open(S.USER, "s1", "Thread #4")
    assert st.open(S.USER, "s1", "")["thread"]["title"] == "Thread #5"   # 4 taken by hand
    assert st.open(S.USER, "s2", "")["thread"]["title"] == "Thread #1"   # per session
    named = st.open("s2", "s2", "", "fyi")
    assert named["thread"]["title"] == "Thread #2" and named["message"]["body"] == "fyi"


def test_t7_read_pages(st):
    tid = st.open(S.USER, "s1", "long")["thread"]["id"]
    seqs = [st.post(S.USER, tid, f"m{i}")["message"]["seq"] for i in range(5)]
    first = st.read(tid, limit=2)
    assert [m["body"] for m in first["messages"]] == ["m0", "m1"] and first["more"] is True
    rest = st.read(tid, after=first["messages"][-1]["seq"])
    assert [m["body"] for m in rest["messages"]] == ["m2", "m3", "m4"] and rest["more"] is False
    assert st.read(tid, after=seqs[-1])["messages"] == []
    with pytest.raises(S.ThreadError):
        st.read(tid, after="x")


def test_t7_read_says_where_the_next_page_starts(st):
    """claunch-trh9f.16: an answer that left messages behind carries ``next``,
    the id of the last message it returned -- the cursor ``after`` takes back.
    A caller pages without unpacking the last message, and an answer that was
    already whole keeps the fields it had (no ``next``)."""
    tid = st.open(S.USER, "s1", "long")["thread"]["id"]
    for i in range(5):
        st.post(S.USER, tid, f"m{i}")
    first = st.read(tid, limit=2)
    assert first["more"] is True and first["next"] == first["messages"][-1]["id"]
    second = st.read(tid, after=first["next"], limit=2)
    assert [m["body"] for m in second["messages"]] == ["m2", "m3"]
    assert second["more"] is True and second["next"] == second["messages"][-1]["id"]
    whole = st.read(tid, after=second["next"], limit=2)
    assert [m["body"] for m in whole["messages"]] == ["m4"]
    assert whole["more"] is False and "next" not in whole
    # paging back from the end never has a next page, so it never names one
    assert "next" not in st.read(tid, before=0, limit=2)


def test_t7_read_pages_from_the_end(st):
    """``before`` reads from the conversation's end (claunch-jfb6u): the pane
    opens long threads at their newest page and walks back, so the direction
    and the ``has_older`` flag have to hold without a full read first."""
    tid = st.open(S.USER, "s1", "long")["thread"]["id"]
    seqs = [st.post(S.USER, tid, f"m{i}")["message"]["seq"] for i in range(5)]
    last = st.read(tid, before=0, limit=2)
    assert [m["body"] for m in last["messages"]] == ["m3", "m4"], "the newest page, oldest first"
    assert last["has_older"] is True and last["before"] is True
    back = st.read(tid, before=last["messages"][0]["seq"], limit=2)
    assert [m["body"] for m in back["messages"]] == ["m1", "m2"] and back["has_older"] is True
    top = st.read(tid, before=back["messages"][0]["seq"], limit=2)
    assert [m["body"] for m in top["messages"]] == ["m0"] and top["has_older"] is False
    # A ``before`` cursor may be a message id too, like ``after``.
    by_id = st.read(tid, before=st.by_mid(tid, last["messages"][0]["id"])["seq"], limit=2)
    assert [m["body"] for m in by_id["messages"]] == ["m1", "m2"]
    # The forward read still says whether anything precedes what it returns.
    forward = st.read(tid, after=seqs[1], limit=2)
    assert [m["body"] for m in forward["messages"]] == ["m2", "m3"] and forward["has_older"] is True
    assert forward["before"] is False
    with pytest.raises(S.ThreadError):
        st.read(tid, before="x")


def test_t7_read_pages_from_a_message_id(st):
    """A message has one name to a reader, its id (claunch-ioter): ``after``
    takes that id and lands on the same page the cursor does."""
    tid = st.open(S.USER, "s1", "long")["thread"]["id"]
    posted = [st.post(S.USER, tid, f"m{i}")["message"] for i in range(4)]
    by_id = st.read(tid, after=posted[0]["id"])
    by_seq = st.read(tid, after=posted[0]["seq"])
    assert [m["body"] for m in by_id["messages"]] == ["m1", "m2", "m3"]
    assert by_id["messages"] == by_seq["messages"]
    # An id that is no message of this thread is refused, not read as the top.
    with pytest.raises(S.ThreadError):
        st.read(tid, after="m-00000000")
    other = st.open(S.USER, "s1", "elsewhere")["thread"]["id"]
    abroad = st.post(S.USER, other, "x")["message"]["id"]
    with pytest.raises(S.ThreadError):
        st.read(tid, after=abroad)


def test_t8_history_across_sessions(st, monkeypatch):
    clock = iter(f"2026-10-14T10:{m:02d}:00+00:00" for m in range(60))
    monkeypatch.setattr(S, "_now", lambda: next(clock))
    a = st.open(S.USER, "s1", "alpha", "a1")["thread"]["id"]
    b = st.open("s2", "s2", "beta", "b1")["thread"]["id"]
    c = st.open(S.USER, "s3", "gamma")["thread"]["id"]
    st.post("s1", a, "a2")                      # alpha is now the most recent
    st.set_status(S.USER, b, "closed")          # ...until beta is closed

    h = st.history()
    assert [t["id"] for t in h["threads"]] == [b, a, c]
    assert h["total"] == 3 and h["page"] == 1 and h["pages"] == 1
    alpha = h["threads"][1]
    assert [(m["author"], m["body"]) for m in alpha["messages"]] == [("user", "a1"), ("agent", "a2")]
    assert alpha["omitted"] == 0 and h["threads"][2]["messages"] == []
    assert [s["session"] for s in h["sessions"]] == ["s2", "s1", "s3"]
    assert all(s["threads"] == 1 for s in h["sessions"])

    p1, p2 = st.history(per_page=2), st.history(page=2, per_page=2)
    assert [t["id"] for t in p1["threads"]] == [b, a] and p1["pages"] == 2
    assert [t["id"] for t in p2["threads"]] == [c]
    assert st.history(page=9, per_page=2)["threads"] == []

    assert [t["id"] for t in st.history(session="s1")["threads"]] == [a]
    assert [t["id"] for t in st.history(status="closed")["threads"]] == [b]
    only = st.history(session="s1", status="closed")
    assert only["threads"] == [] and only["total"] == 0 and only["pages"] == 1
    assert len(only["sessions"]) == 3           # the filter's choices do not shrink with it

    with pytest.raises(S.ThreadError):
        st.history(page="x")
    with pytest.raises(S.ThreadError):
        st.history(status="gone")


def test_t8_history_keeps_the_last_messages(st, monkeypatch):
    # Two limits, two names (claunch-8aw16.4): the page carries a preview of
    # each thread and says how many a single thread read can still add, up to
    # the ceiling HISTORY_MESSAGES.
    monkeypatch.setattr(S, "HISTORY_MESSAGES", 3)
    monkeypatch.setattr(S, "HISTORY_PREVIEW", 2)
    tid = st.open(S.USER, "s1", "long")["thread"]["id"]
    for i in range(5):
        st.post(S.USER, tid, f"m{i}")
    t = st.history()["threads"][0]
    assert [m["body"] for m in t["messages"]] == ["m3", "m4"] and t["omitted"] == 3
    assert t["more"] == 1 and t["total_messages"] == 5     # one read adds up to the ceiling
    whole = st.history(messages=S.HISTORY_MESSAGES)["threads"][0]
    assert [m["body"] for m in whole["messages"]] == ["m2", "m3", "m4"]
    assert whole["omitted"] == 2 and whole["more"] == 0
    assert st.history(per_page=10_000)["per_page"] == S.HISTORY_MAX_PAGE


# -- T9 images on a message (claunch-shl2r) ---------------------------------

IMG = {"name": "0123456789abcdef0123.png", "type": "image/png", "bytes": 12}


def test_t9_a_user_message_carries_images_and_may_have_no_text(st):
    res = st.open(S.USER, "s1", "Bug", images=[IMG])
    m = res["message"]
    assert m["body"] == "" and m["images"] == [IMG]
    tid = res["thread"]["id"]
    res = st.post(S.USER, tid, "and this", images=[IMG])
    assert res["message"]["images"] == [IMG]
    st.post("s1", tid, "seen")
    got = st.read(tid)["messages"]
    assert [m["images"] for m in got] == [[IMG], [IMG], []]
    assert st.has_image(tid, IMG["name"])
    assert not st.has_image(tid, "fedcba98765432100000.png")
    assert not st.has_image(tid, "../threads.sqlite3")


def test_t9_bad_images(st):
    tid = st.open(S.USER, "s1", "Bug")["thread"]["id"]
    with pytest.raises(S.ThreadError, match="text is required"):
        st.post(S.USER, tid, "", images=[])
    with pytest.raises(S.ThreadError, match="not a stored thread image"):
        st.post(S.USER, tid, "x", images=[{"name": "../../etc/passwd"}])
    with pytest.raises(S.ThreadError, match="at most"):
        st.post(S.USER, tid, "x", images=[IMG] * (S.MAX_IMAGES + 1))
    assert st.read(tid)["messages"] == []


def test_t9_the_agent_attaches_images_too(st):
    """The owning session attaches images the way the user does
    (claunch-euaz6): on its own message, alone or with text, when it opens
    a thread or replies in one; another session still may not write there."""
    res = st.open("s1", "s1", "Chart", "here it is", images=[IMG])
    tid = res["thread"]["id"]
    assert res["message"]["author"] == S.AGENT and res["message"]["images"] == [IMG]
    only = st.post("s1", tid, "", images=[IMG])["message"]
    assert only["body"] == "" and only["images"] == [IMG]
    assert st.has_image(tid, IMG["name"])
    with pytest.raises(S.Forbidden):
        st.post("s2", tid, "", images=[IMG])
    assert [m["images"] for m in st.read(tid)["messages"]] == [[IMG], [IMG]]


def test_t9_an_images_only_reply_has_a_notice_line(st):
    """The rail's excerpt counts a reply's pictures, so an images-only reply
    is not a blank notice card (claunch-euaz6)."""
    tid = st.open(S.USER, "s1", "Chart", "show me")["thread"]["id"]
    st.post("s1", tid, "", images=[IMG, IMG])
    st.post("s1", tid, "with words", images=[IMG])
    st.post("s1", tid, "words only")
    assert [r["excerpt"] for r in st.rail()["sessions"]["s1"]["replies"]] == [
        "\U0001f5bc \uc774\ubbf8\uc9c0 2\uc7a5", "with words \U0001f5bc1", "words only"]


def test_t9_a_v2_database_is_rebuilt_with_its_rows(tmp_path):
    import sqlite3
    path = tmp_path / "threads.sqlite3"
    db = sqlite3.connect(str(path))
    db.executescript("""
    CREATE TABLE threads (id TEXT PRIMARY KEY, session TEXT NOT NULL, title TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open', opened_by TEXT NOT NULL, last_seq INTEGER NOT NULL DEFAULT 0,
        agent_read INTEGER NOT NULL DEFAULT 0, qa TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE messages (seq INTEGER PRIMARY KEY AUTOINCREMENT, thread TEXT NOT NULL REFERENCES threads (id),
        session TEXT NOT NULL, author TEXT NOT NULL CHECK (author IN ('user', 'agent')),
        body TEXT NOT NULL CHECK (length(body) > 0), at TEXT NOT NULL);
    CREATE INDEX messages_thread ON messages (thread, seq);
    INSERT INTO threads VALUES ('th-aaaaaa', 's1', 'Old', 'open', 'user', 7, 0, NULL, 't', 't');
    INSERT INTO messages VALUES (5, 'th-aaaaaa', 's1', 'user', 'hello', 't');
    INSERT INTO messages VALUES (7, 'th-aaaaaa', 's1', 'agent', 'hi', 't');
    PRAGMA user_version = 2;
    """)
    db.close()
    st = S.ThreadStore(path)
    got = st.read("th-aaaaaa")["messages"]
    assert [(m["seq"], m["body"], m["images"]) for m in got] == [(5, "hello", []), (7, "hi", [])]
    m = st.post(S.USER, "th-aaaaaa", "", images=[IMG])["message"]
    assert m["seq"] == 8                                  # the sequence goes on past the old rows
    S.ThreadStore(path)                                   # a second open is a no-op
    assert len(st.read("th-aaaaaa")["messages"]) == 3


def test_t10_the_user_or_the_owner_invites_and_a_guest_only_writes(st):
    tid = st.open(S.USER, "s1", "Review", "look at this")["thread"]["id"]
    res = st.invite(S.USER, tid, "s2")
    assert res["added"] is True and [g["session"] for g in res["thread"]["guests"]] == ["s2"]
    assert res["thread"]["guests"][0]["invited_by"] == "user"
    assert st.invite(S.USER, tid, "s2")["added"] is False          # twice is one guest
    assert st.invite("s1", tid, "s3")["thread"]["guests"][1]["invited_by"] == "s1"
    with pytest.raises(S.Forbidden):
        st.invite("s2", tid, "s4")                                # a guest does not invite
    with pytest.raises(S.Forbidden):
        st.invite("s9", tid, "s4")                                # nor does a stranger
    with pytest.raises(S.ThreadError):
        st.invite(S.USER, tid, "s1")                              # the owner is no guest
    with pytest.raises(S.ThreadError):
        st.invite(S.USER, tid, "")
    m = st.post("s2", tid, "consider X")
    assert m["as"] == S.GUEST
    assert (m["message"]["author"], m["message"]["guest"]) == ("guest", "s2")
    assert m["thread"]["agent_unread"] == 2                       # the user's and the guest's
    with pytest.raises(S.Forbidden):
        st.set_status("s2", tid, "closed")
    with pytest.raises(S.Forbidden):
        st.rename("s2", tid, "mine now")
    with pytest.raises(S.Forbidden):
        st.post("s9", tid, "hi")                                  # not a guest
    assert st.post("s1", tid, "ok")["message"]["author"] == "agent"
    assert "guest" not in st.read(tid)["messages"][0]


def test_t10_guest_threads_are_listed_apart_with_their_unread(st):
    tid = st.open(S.USER, "s1", "Review", "one")["thread"]["id"]
    st.open(S.USER, "s2", "own")
    st.invite("s1", tid, "s2")
    st.post("s1", tid, "two")
    doc = st.list("s2")
    assert [t["title"] for t in doc["threads"]] == ["own"]
    [g] = doc["guest_threads"]
    assert (g["id"], g["session"], g["guest"]["invited_by"], g["guest"]["unread"]) == (tid, "s1", "s1", 2)
    assert g["guest"]["owner_unread"] == 1                        # the owner's "two"
    st.read(tid, reader="s2")
    assert st.list("s2")["guest_threads"][0]["guest"]["unread"] == 0
    assert st.list("s2")["guest_threads"][0]["guest"]["owner_unread"] == 0
    st.post("s2", tid, "advice")                                  # its own message is not unread
    st.post(S.USER, tid, "thanks")
    assert st.list("s2")["guest_threads"][0]["guest"]["unread"] == 1
    assert st.list("s2")["guest_threads"][0]["guest"]["owner_unread"] == 0   # the user's, not the owner's
    assert st.read(tid, reader="s2")["thread"]["agent_read"] == 2  # still the owner's last reply
    st.post("s1", tid, "my answer")
    assert st.list("s2")["guest_threads"][0]["guest"]["owner_unread"] == 1   # counted since that read
    assert st.read(tid, reader="s2")["thread"]["agent_read"] == 5  # its own post moves it
    assert st.list("s1")["guest_threads"] == []
    st.set_status(S.USER, tid, "closed")
    assert st.list("s2", closed=False)["guest_threads"] == []


def test_t10_uninvite_and_leave(st):
    tid = st.open(S.USER, "s1", "Review")["thread"]["id"]
    for g in ("s2", "s3", "s4"):
        st.invite(S.USER, tid, g)
    with pytest.raises(S.Forbidden):
        st.uninvite("s3", tid, "s2")                              # one guest does not remove another
    assert st.uninvite("s2", tid, "s2")["removed"] is True        # leaving
    assert st.uninvite("s1", tid, "s3")["thread"]["guests"][0]["session"] == "s4"
    assert st.uninvite(S.USER, tid, "s4")["thread"]["guests"] == []
    with pytest.raises(S.NotFound):
        st.uninvite(S.USER, tid, "s4")
    with pytest.raises(S.Forbidden):
        st.post("s2", tid, "still here?")
    assert st.list("s2")["guest_threads"] == []
    assert st.guests_of(tid) == []


def test_t10_a_guest_post_does_not_reopen_a_closed_thread(st):
    # claunch-mgh8x: a guest may not reopen a thread any more than close it.
    tid = st.open(S.USER, "s1", "Review")["thread"]["id"]
    st.invite(S.USER, tid, "s2")
    st.set_status(S.USER, tid, "closed")
    res = st.post("s2", tid, "one more thought")
    assert res["reopened"] is False and res["as"] == S.GUEST
    assert res["thread"]["status"] == "closed" and res["message"]["guest"] == "s2"
    assert st.get(tid)["status"] == "closed"
    assert st.post(S.USER, tid, "back to it")["reopened"] is True     # the user still reopens
    assert st.get(tid)["status"] == "open"


def test_t11_an_agent_post_does_not_reopen_a_closed_thread(st):
    # claunch-8aw16.16 (A+B): closing is the person tidying the list, so the
    # owner's reply is a message in the thread and not a reason to bring it
    # back. The user's own post still reopens it.
    tid = st.open("s1", "s1", "Deploy notes", "first")["thread"]["id"]
    st.set_status(S.USER, tid, "closed")
    res = st.post("s1", tid, "one more note")
    assert res["reopened"] is False and res["as"] == S.AGENT
    assert res["thread"]["status"] == "closed"
    assert st.get(tid)["status"] == "closed"
    assert res["message"]["body"] == "one more note"      # the message itself is kept
    # ... and the thread says how much came after the close, so the list can
    # keep showing it instead of folding it away.
    assert res["thread"]["new_posts"] == 1
    st.post("s1", tid, "and another")
    assert st.get(tid)["new_posts"] == 2
    assert st.post(S.USER, tid, "back to it")["reopened"] is True
    assert st.get(tid)["status"] == "open"
    assert st.get(tid)["new_posts"] == 0                   # an open thread has nothing to count


def test_t11_new_posts_are_counted_from_the_closing_moment(st):
    tid = st.open("s1", "s1", "topic", "one")["thread"]["id"]
    st.post("s1", tid, "two")
    assert st.get(tid)["new_posts"] == 0                   # never closed: nothing was missed
    closed = st.set_status(S.USER, tid, "closed")["thread"]
    assert closed["new_posts"] == 0 and closed["closed_seq"] == closed["last_seq"]
    st.post("s1", tid, "three")                            # after the close
    assert st.get(tid)["new_posts"] == 1
    # Reopening and closing again moves the mark: what was said while it was
    # open is not "since the close" any more.
    st.post(S.USER, tid, "four")
    again = st.set_status(S.USER, tid, "closed")["thread"]
    assert again["new_posts"] == 0
    st.post("s1", tid, "five")
    assert st.get(tid)["new_posts"] == 1


def test_t10_an_ended_guest_is_dropped_everywhere(st):
    # claunch-tee5g: the exit hook's store call.
    a = st.open(S.USER, "s1", "A")["thread"]["id"]
    b = st.open(S.USER, "s3", "B")["thread"]["id"]
    for tid in (a, b):
        st.invite(S.USER, tid, "s2")
    st.invite(S.USER, a, "s4")
    st.post("s2", a, "advice")
    left = st.drop_guest("s2")
    # claunch-p9wes.1: the threads it left are returned, with its name.
    assert sorted((t["id"], t["session"], t["guest"]) for t in left) == sorted(
        [(a, "s1", "s2"), (b, "s3", "s2")])
    assert st.guests_of(a) == ["s4"] and st.guests_of(b) == []
    assert st.list("s2")["guest_threads"] == []
    msgs = st.read(a)["messages"]
    assert [m["guest"] for m in msgs if m.get("guest")] == ["s2"]    # what it wrote stays
    assert msgs[-1]["author"] == S.SYSTEM and msgs[-1]["kind"] == "system" and "s2" in msgs[-1]["body"]
    assert st.read(b)["messages"][-1]["author"] == S.SYSTEM
    assert st.drop_guest("s2") == []


def test_t10_a_departure_notice_keeps_a_closed_thread_closed(st):
    # claunch-p9wes.1: the notice is a record, not a reply.
    tid = st.open(S.USER, "s1", "Review")["thread"]["id"]
    st.invite(S.USER, tid, "s2")
    st.set_status(S.USER, tid, "closed")
    [left] = st.drop_guest("s2")
    assert (left["id"], left["status"]) == (tid, "closed")
    assert st.get(tid)["status"] == "closed"
    assert [m["author"] for m in st.read(tid)["messages"]] == [S.SYSTEM]


def test_t10_guest_paused_keeps_the_seat_and_writes_one_silent_record(st):
    # claunch-nfj9a: a pause is not an ending -- the seats stay and each
    # thread gets one silent, closed-thread-preserving system message.
    a = st.open(S.USER, "s1", "A")["thread"]["id"]
    b = st.open(S.USER, "s3", "B")["thread"]["id"]
    for tid in (a, b):
        st.invite(S.USER, tid, "s2")
    st.set_status(S.USER, b, "closed")
    stamp = {"session": "s2", "at": "2026-12-11T09:00:00+00:00"}
    wrote = st.guest_paused("s2", lambda t: "s2 paused", pause=stamp)
    assert sorted((t["id"], t["session"], t["guest"]) for t in wrote) == sorted(
        [(a, "s1", "s2"), (b, "s3", "s2")])
    assert st.guests_of(a) == ["s2"] and st.guests_of(b) == ["s2"]   # the seat stays
    assert sorted(t["id"] for t in st.list("s2")["guest_threads"]) == sorted([a, b])
    for tid in (a, b):
        last = st.read(tid)["messages"][-1]
        assert last["author"] == S.SYSTEM and last["kind"] == "system"
        assert last["body"] == "s2 paused"
        assert last["data"] == {S.SILENT: True, "pause": stamp}
    assert st.get(b)["status"] == "closed"
    # The same pause writes nothing a second time; a new pause writes again.
    assert st.guest_paused("s2", lambda t: "again", pause=stamp) == []
    assert len(st.read(a)["messages"]) == 1
    st.guest_paused("s2", lambda t: "new", pause={"session": "s2", "at": "2026-12-12T00:00:00+00:00"})
    assert [m["body"] for m in st.read(a)["messages"]] == ["s2 paused", "new"]
    # A session with no guest row is someone else's; nothing is written.
    assert st.guest_paused("s9", lambda t: "x", pause=stamp) == []


def test_t10_guest_limits(st):
    tid = st.open(S.USER, "s1", "Review")["thread"]["id"]
    for i in range(S.MAX_GUESTS):
        st.invite(S.USER, tid, f"g{i}")
    with pytest.raises(S.Conflict):
        st.invite(S.USER, tid, "one-more")
    with pytest.raises(S.ThreadError):
        st.invite(S.USER, tid, S.operator_owner("op1"))
    op = st.import_thread(S.operator_owner("op1"), "conv", [{"author": "user", "body": "hi"}])
    with pytest.raises(S.ThreadError):
        st.invite(S.USER, op, "s2")
    st.delete_owner(S.operator_owner("op1"))


def test_t10_a_v5_database_is_rebuilt_to_v6_with_its_rows(tmp_path):
    import sqlite3
    path = tmp_path / "threads.sqlite3"
    db = sqlite3.connect(str(path))
    db.executescript("""
    CREATE TABLE threads (id TEXT PRIMARY KEY, session TEXT NOT NULL, title TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open', opened_by TEXT NOT NULL, last_seq INTEGER NOT NULL DEFAULT 0,
        agent_read INTEGER NOT NULL DEFAULT 0, qa TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE messages (seq INTEGER PRIMARY KEY AUTOINCREMENT, thread TEXT NOT NULL REFERENCES threads (id),
        session TEXT NOT NULL, author TEXT NOT NULL CHECK (author IN ('user', 'agent', 'system')),
        body TEXT NOT NULL, at TEXT NOT NULL, images TEXT,
        kind TEXT NOT NULL DEFAULT 'message' CHECK (kind IN ('message', 'ask', 'dispatch', 'system')),
        ref TEXT, data TEXT, files TEXT,
        CHECK (length(body) > 0 OR images IS NOT NULL OR files IS NOT NULL));
    INSERT INTO threads VALUES ('th-aaaaaa', 's1', 'Old', 'open', 'user', 7, 0, NULL, 't', 't');
    INSERT INTO messages (seq, thread, session, author, body, at, files)
        VALUES (5, 'th-aaaaaa', 's1', 'user', '', 't', '[{"id": "0123456789abcdef0123", "name": "a.bin", "bytes": 3}]');
    INSERT INTO messages (seq, thread, session, author, body, at) VALUES (7, 'th-aaaaaa', 's1', 'agent', 'hi', 't');
    PRAGMA user_version = 5;
    """)
    db.close()
    st = S.ThreadStore(path)
    got = st.read("th-aaaaaa")["messages"]
    assert [(m["seq"], m["author"], m.get("files")) for m in got] == [
        (5, "user", [{"id": "0123456789abcdef0123", "name": "a.bin", "bytes": 3}]), (7, "agent", None)]
    st.invite(S.USER, "th-aaaaaa", "s2")
    assert st.post("s2", "th-aaaaaa", "advice")["message"]["seq"] == 8
    S.ThreadStore(path)                                           # a second open is a no-op
    assert len(st.read("th-aaaaaa")["messages"]) == 3
    with sqlite3.connect(str(path)) as raw:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == S.SCHEMA_VERSION == 16
    # v7 (claunch-vkkmp): the rows written before the column existed get an
    # id too, derived from their seq so the backfill cannot collide.
    ids = [m["id"] for m in st.read("th-aaaaaa")["messages"]]
    assert ids[:2] == ["m-00000005", "m-00000007"] and re.fullmatch(r"m-[0-9a-f]{8}", ids[2])


def test_t11_the_agent_asks_and_the_user_answers(st):
    """claunch-etw0s: a session thread holds the agent's simple ask
    (thread_ask) and the user's answer is recorded on the entry."""
    tid = st.open("s1", "s1", "ship it?", "context")["thread"]["id"]
    ask = st.post("s1", tid, "이대로 착지할까요?", kind="ask",
                  data={"type": "approve", "choices": [], "answer": None})["message"]
    assert ask["kind"] == "ask" and ask["data"]["answer"] is None
    assert st.open_asks("s1") == 1

    with pytest.raises(S.Forbidden):
        st.answer("s1", tid, ask["seq"], decision="approve")     # the asking session waits
    with pytest.raises(S.ThreadError):
        st.answer(S.USER, tid, ask["seq"], decision="yes")       # approve takes approve/deny

    answered = st.answer(S.USER, tid, ask["seq"], decision="approve", text="go")
    assert answered["data"]["answer"]["decision"] == "approve"
    assert answered["data"]["answer"]["text"] == "go" and answered["data"]["answer"]["at"]
    assert st.open_asks("s1") == 0
    # the same answer again is idempotent; a different one is a conflict
    again = st.answer(S.USER, tid, ask["seq"], decision="approve", text="go")
    assert again["data"]["answer"] == answered["data"]["answer"]
    with pytest.raises(S.Conflict):
        st.answer(S.USER, tid, ask["seq"], decision="deny")

    with pytest.raises(S.NotFound):
        st.answer(S.USER, tid, 9999, decision="approve")
    plain = st.post(S.USER, tid, "not an ask")["message"]
    with pytest.raises(S.NotFound):
        st.answer(S.USER, tid, plain["seq"], decision="approve")


def test_t12_the_list_carries_the_waiting_asks(st):
    """claunch-6djkn: the session's list carries its unanswered asks -- what
    the pane's ask tab draws. The predicate is the one open_asks counts, so
    the tab and the 50-card bound cannot disagree: an answered ask and one the
    user withdraws leave the list exactly as they free a slot."""
    tid = st.open("s1", "s1", "ship it?", "context")["thread"]["id"]
    other = st.open("s1", "s1", "second", "")["thread"]["id"]
    a1 = st.post("s1", tid, "첫 줄\n둘째 줄", kind="ask",
                 data={"type": "approve", "choices": [], "answer": None})["message"]
    a2 = st.post("s1", other, "고를까요?", kind="ask",
                 data={"type": "choice", "choices": ["a", "b"], "answer": None})["message"]
    a3 = st.post("s1", tid, "철회할 질문", kind="ask",
                 data={"type": "text", "choices": [], "answer": None})["message"]
    gate = {"kind": "ask", "cwd": "/x", "scope": "s1", "ask": "ask2-9",
            "instance": "a@1", "label": "a", "prompt": "go?", "options": [],
            "unavailable": [], "result": None}
    a4 = st.post("s1", other, "a — go?", kind="ask",
                 data={"type": "approve", "choices": [], "answer": None, "gate": gate})["message"]
    # A choice ask's options ride the list (claunch-6djkn.2): the card answers
    # it in place, so it needs the options it would otherwise read a thread for.
    a5 = st.post("s1", tid, "고르세요", kind="ask",
                 data={"type": "choice", "choices": ["x", "y"], "answer": None})["message"]

    st.answer(S.USER, other, a2["seq"], decision="a")
    st.withdraw(S.USER, tid, a3["seq"], kind="cancel")

    asks = st.list("s1")["asks"]
    assert [a["seq"] for a in asks] == [a1["seq"], a4["seq"], a5["seq"]]   # a1, the gate, the choice
    only = asks[0]
    assert (only["thread"], only["title"], only["id"], only["type"]) == (
        tid, "ship it?", a1["id"], "approve")
    assert only["text"] == "첫 줄"                    # one line: the card's body
    assert only["gate"] is None
    assert asks[1]["gate"] == {"kind": "ask", "scope": "s1", "child": None}
    assert asks[1]["choices"] == [] and asks[0]["choices"] == []
    assert asks[2]["choices"] == ["x", "y"]          # the choice card's options
    assert st.open_asks("s1") == len(asks) == 3

    # another session's asks stay out of this list; its own list has them.
    s2tid = st.open("s2", "s2", "theirs", "")["thread"]["id"]
    st.post("s2", s2tid, "s2's question", kind="ask",
            data={"type": "text", "choices": [], "answer": None})
    assert [a["title"] for a in st.list("s1")["asks"]] == ["ship it?", "second", "ship it?"]
    assert [a["title"] for a in st.list("s2")["asks"]] == ["theirs"]


def test_t13_the_stores_leave_out_asks_a_caller_settles(st):
    """claunch-8aw16.1: the 「답변 대기」 reads take back the message ids a run
    has settled, so an ask whose gate closed leaves the list, the per-thread
    count and the oldest-ask pointer -- while the plain asks beside it stay.

    ``open_gate_asks`` is what the daemon asks for the candidates: the gate's
    identity it needs to judge them (cwd, scope, ask/instance) and nothing of
    the run's state, which lives outside this database."""
    tid = st.open("s1", "s1", "ship it?", "")["thread"]["id"]
    plain = st.post("s1", tid, "free?", kind="ask",
                    data={"type": "text", "choices": [], "answer": None})["message"]
    gate = {"kind": "ask", "cwd": "/x", "scope": "s1", "ask": "ask2-9",
            "instance": "a@1", "label": "a", "prompt": "go?", "options": [],
            "unavailable": [], "result": None}
    gated = st.post("s1", tid, "a — go?", kind="ask",
                    data={"type": "approve", "choices": [], "answer": None, "gate": gate})["message"]

    (row,) = st.open_gate_asks(session="s1")
    assert (row["thread"], row["seq"], row["id"]) == (tid, gated["seq"], gated["id"])
    assert row["gate"]["ask"] == "ask2-9" and row["gate"]["cwd"] == "/x"
    assert st.open_gate_asks(session="s2") == []
    # a plain ask is not a candidate: there is no run to ask about it
    assert [r["id"] for r in st.open_gate_asks()] == [gated["id"]]

    assert [a["seq"] for a in st.list("s1")["asks"]] == [plain["seq"], gated["seq"]]
    left = st.list("s1", exclude_asks={gated["id"]})["asks"]
    assert [a["seq"] for a in left] == [plain["seq"]]
    ix = {t["id"]: t for t in st.index(session="s1")["threads"]}
    assert ix[tid]["open_asks"] == 2 and ix[tid]["open_ask_id"] == plain["id"]
    ix = {t["id"]: t for t in st.index(session="s1", exclude_asks={gated["id"]})["threads"]}
    assert ix[tid]["open_asks"] == 1 and ix[tid]["open_ask_seq"] == plain["seq"]
    # the bound counts what is still waiting: a settled gate frees nothing by
    # itself (the person never answered the thread), so it stays as it was.
    assert st.open_asks("s1") == 2
    # ... until the caller hands the id back, at which point the same
    # exclusion the lists took moves the 50-card bound too (review, s7450).
    assert st.open_asks("s1", exclude={gated["id"]}) == 1


def test_t13_a_message_without_a_mid_stays_counted(st):
    """claunch-8aw16.1 review (s7450): a row with no ``mid`` is not dropped by
    an exclusion.

    ``mid`` is nullable -- rows written before the column existed have none
    until the backfill runs, and ``NULL NOT IN (...)`` is NULL, which ``WHERE``
    reads as false. Passing any exclusion would then make such a row vanish
    from the list and the count although nobody judged it, so the SQL keeps a
    NULL arm and this test pins it."""
    tid = st.open("s1", "s1", "old ask", "")["thread"]["id"]
    plain = st.post("s1", tid, "free?", kind="ask",
                    data={"type": "text", "choices": [], "answer": None})["message"]
    gated = st.post("s1", tid, "a — go?", kind="ask",
                    data={"type": "approve", "choices": [], "answer": None,
                          "gate": {"kind": "ask", "cwd": "/x", "scope": "s1", "ask": "ask2-9",
                                   "instance": "a@1", "label": "a", "prompt": "go?",
                                   "options": [], "unavailable": [], "result": None}})["message"]
    with st._write() as db:                                       # a pre-column row
        db.execute("UPDATE messages SET mid = NULL WHERE seq = ?", (plain["seq"],))

    assert [a["seq"] for a in st.list("s1", exclude_asks={gated["id"]})["asks"]] == [plain["seq"]]
    ix = {t["id"]: t for t in st.index(session="s1", exclude_asks={gated["id"]})["threads"]}
    assert ix[tid]["open_asks"] == 1 and ix[tid]["open_ask_seq"] == plain["seq"]
    assert st.open_asks("s1", exclude={gated["id"]}) == 1


def test_t11_choice_and_text_asks(st):
    tid = st.open("s1", "s1", "pick")["thread"]["id"]
    choice = st.post("s1", tid, "어느 쪽?", kind="ask",
                     data={"type": "choice", "choices": ["a", "b"], "answer": None})["message"]
    with pytest.raises(S.ThreadError):
        st.answer(S.USER, tid, choice["seq"], decision="c")
    assert st.answer(S.USER, tid, choice["seq"], decision="b")["data"]["answer"]["decision"] == "b"

    text = st.post("s1", tid, "의견을 들려주세요", kind="ask",
                   data={"type": "text", "choices": [], "answer": None})["message"]
    with pytest.raises(S.ThreadError):
        st.answer(S.USER, tid, text["seq"])                       # a text ask needs its note
    out = st.answer(S.USER, tid, text["seq"], text="  이렇게  ")
    assert out["data"]["answer"]["decision"] is None
    assert out["data"]["answer"]["text"] == "이렇게"
    assert st.open_asks("s1") == 0                                # both asks are answered


def test_t11_a_gate_answer_keeps_the_runs_receipt(st):
    """claunch-1kd6q: an ask that carries a run gate records the run's receipt
    beside the person's answer -- the run was moved before this write, and the
    entry says what it did with the answer."""
    tid = st.open("s1", "s1", "gate")["thread"]["id"]
    gate = {"kind": "ask", "cwd": "/x", "scope": "s1", "ask": "ask2-1",
            "instance": "a@1", "label": "a", "prompt": "go?", "options": [],
            "unavailable": [], "result": None}
    ask = st.post("s1", tid, "a — go?", kind="ask",
                  data={"type": "approve", "choices": [], "answer": None,
                        "gate": gate})["message"]
    receipt = {"kind": "ask", "decision": "approve", "ask": "ask2-1",
               "run": "r1", "run_status": "running"}
    out = st.answer(S.USER, tid, ask["seq"], decision="approve", gate_result=receipt)
    assert out["data"]["answer"]["decision"] == "approve"
    assert out["data"]["gate"]["result"] == receipt
    assert out["data"]["gate"]["ask"] == "ask2-1"          # the snapshot is kept
    # an ask without a gate ignores the argument rather than inventing one
    plain = st.post("s1", tid, "plain?", kind="ask",
                    data={"type": "approve", "choices": [], "answer": None})["message"]
    out = st.answer(S.USER, tid, plain["seq"], decision="deny", gate_result=receipt)
    assert "gate" not in out["data"]


def test_t11_retrying_the_same_answer_is_idempotent_across_time(st, monkeypatch):
    """claunch-etw0s rework (reviewer s1389-rev): the idempotency comparison
    excludes the ``at`` stamp -- like the operator conversation's answer --
    so a retried same answer is not a conflict even after the second moves."""
    import itertools

    from claude_launcher.threads import store as store_mod
    tid = st.open("s1", "s1", "again?")["thread"]["id"]
    ask = st.post("s1", tid, "한 번 더?", kind="ask",
                  data={"type": "approve", "choices": [], "answer": None})["message"]
    tick = itertools.count()
    monkeypatch.setattr(store_mod, "_now", lambda: f"2026-10-22T00:00:{next(tick):02d}+00:00")
    first = st.answer(S.USER, tid, ask["seq"], decision="approve", text="go")
    retried = st.answer(S.USER, tid, ask["seq"], decision="approve", text="go")
    assert retried["data"]["answer"] == first["data"]["answer"]
    with pytest.raises(S.Conflict):
        st.answer(S.USER, tid, ask["seq"], decision="deny")


def test_t16_the_user_withdraws_an_ask_instead_of_answering_it(st):
    """claunch-c6wtt: the user calls off the agent's ask -- ``cancel`` drops
    the question, ``rediscuss`` drops it and asks for a reworked one (and
    needs the note saying why). A withdrawn ask stops counting against the
    open-ask bound and can no longer be answered; an answered one cannot be
    withdrawn, and a gate is the run's to settle."""
    tid = st.open("s1", "s1", "ship it?")["thread"]["id"]
    ask = st.post("s1", tid, "질문?", kind="ask",
                  data={"type": "approve", "choices": [], "answer": None})["message"]
    assert st.open_asks("s1") == 1

    with pytest.raises(S.Forbidden):
        st.withdraw("s2", tid, ask["seq"], kind="cancel", text="x")  # another session is refused
    with pytest.raises(S.ThreadError):
        st.withdraw(S.USER, tid, ask["seq"], kind="maybe")         # a known kind only
    with pytest.raises(S.ThreadError):
        st.withdraw(S.USER, tid, ask["seq"], kind="rediscuss")     # rediscuss takes a comment

    out = st.withdraw(S.USER, tid, ask["seq"], kind="rediscuss", text="  다시 설계해 주세요  ")
    assert out["data"]["withdrawal"]["kind"] == "rediscuss"
    assert out["data"]["withdrawal"]["text"] == "다시 설계해 주세요"
    assert out["data"]["withdrawal"]["at"] and out["data"]["answer"] is None
    assert st.open_asks("s1") == 0                                 # no longer holds a slot

    again = st.withdraw(S.USER, tid, ask["seq"], kind="rediscuss", text="다시 설계해 주세요")
    assert again["data"]["withdrawal"] == out["data"]["withdrawal"]  # idempotent
    with pytest.raises(S.Conflict):
        st.withdraw(S.USER, tid, ask["seq"], kind="cancel")        # a different kind conflicts
    with pytest.raises(S.Conflict):
        st.answer(S.USER, tid, ask["seq"], decision="approve")     # withdrawn is not answerable

    plain = st.post(S.USER, tid, "not an ask")["message"]
    with pytest.raises(S.NotFound):
        st.withdraw(S.USER, tid, plain["seq"])
    with pytest.raises(S.NotFound):
        st.withdraw(S.USER, tid, 9999)

    answered = st.post("s1", tid, "답한 질문", kind="ask",
                       data={"type": "approve", "choices": [], "answer": None})["message"]
    st.answer(S.USER, tid, answered["seq"], decision="approve")
    with pytest.raises(S.Conflict):
        st.withdraw(S.USER, tid, answered["seq"])

    gate = st.post("s1", tid, "gate?", kind="ask",
                   data={"type": "approve", "choices": [], "answer": None,
                         "gate": {"kind": "ask", "scope": "s1", "ask": "ask2-1", "state": "open"}})["message"]
    with pytest.raises(S.ThreadError):
        st.withdraw(S.USER, tid, gate["seq"])


def test_t16b_the_asking_session_cancels_its_own_ask_with_a_reason(st):
    """claunch-8aw16.14: the session that asked may call its ask off once the
    question stopped mattering. It only cancels, always with the reason the
    user reads in place of the question, and the record says it was the
    agent. Answered asks, gate asks and other sessions stay refused."""
    tid = st.open("s1", "s1", "ship it?")["thread"]["id"]
    ask = st.post("s1", tid, "질문?", kind="ask",
                  data={"type": "approve", "choices": [], "answer": None})["message"]
    assert st.open_asks("s1") == 1

    with pytest.raises(S.ThreadError):
        st.withdraw("s1", tid, ask["seq"], kind="cancel")          # a reason is required
    with pytest.raises(S.ThreadError):
        st.withdraw("s1", tid, ask["seq"], kind="rediscuss", text="x")  # rediscuss is the user's
    with pytest.raises(S.Forbidden):
        st.withdraw("s2", tid, ask["seq"], kind="cancel", text="x")     # not s2's thread
    st.invite("s1", tid, "s2")
    with pytest.raises(S.Forbidden):
        st.withdraw("s2", tid, ask["seq"], kind="cancel", text="x")     # a guest neither

    out = st.withdraw("s1", tid, ask["seq"], kind="cancel", text="  다른 경로로 답을 얻음  ")
    wd = out["data"]["withdrawal"]
    assert (wd["kind"], wd["text"], wd["by"]) == ("cancel", "다른 경로로 답을 얻음", "agent")
    assert wd["at"] and out["data"]["answer"] is None
    assert st.open_asks("s1") == 0
    with pytest.raises(S.Conflict):
        st.answer(S.USER, tid, ask["seq"], decision="approve")     # withdrawn is not answerable

    answered = st.post("s1", tid, "답한 질문", kind="ask",
                       data={"type": "approve", "choices": [], "answer": None})["message"]
    st.answer(S.USER, tid, answered["seq"], decision="approve")
    with pytest.raises(S.Conflict):
        st.withdraw("s1", tid, answered["seq"], kind="cancel", text="x")

    gate = st.post("s1", tid, "gate?", kind="ask",
                   data={"type": "approve", "choices": [], "answer": None,
                         "gate": {"kind": "ask", "scope": "s1", "ask": "ask2-1", "state": "open"}})["message"]
    with pytest.raises(S.ThreadError):
        st.withdraw("s1", tid, gate["seq"], kind="cancel", text="x")

    mine = st.post("s1", tid, "또 질문", kind="ask",
                   data={"type": "approve", "choices": [], "answer": None})["message"]
    assert st.withdraw(S.USER, tid, mine["seq"])["data"]["withdrawal"]["by"] == "user"


def test_t12_the_stamp_moves_on_what_the_page_shows(st, monkeypatch):
    clock = iter(["2026-10-22T10:00:00+00:00"] * 50)    # every change in the same second
    monkeypatch.setattr(S, "_now", lambda: next(clock))
    seen = [st.stamp()]

    def moved():
        now = st.stamp()
        assert now not in seen
        seen.append(now)

    tid = st.open(S.USER, "s1", "plan", "hi")["thread"]["id"]
    moved()
    st.post("s1", tid, "reply")
    moved()
    st.set_status(S.USER, tid, "closed")
    moved()
    st.rename(S.USER, tid, "a longer plan")
    moved()
    st.open(S.USER, "s2", "other")
    moved()
    st.read(tid, reader="s1")                      # an agent's read position is not shown
    assert st.stamp() == seen[-1]
    # An operator's conversation is not on the page.
    st.open(S.USER, S.OPERATOR_PREFIX + "op1", "talk", "x")
    assert st.stamp() == seen[-1]


def test_t12_since_answers_unchanged_until_something_moves(st):
    tid = st.open(S.USER, "s1", "plan", "hi")["thread"]["id"]
    ix = st.index()
    assert ix["stamp"] == st.stamp() and ix["threads"]
    assert st.index(since=ix["stamp"]) == {"unchanged": True, "stamp": ix["stamp"]}
    h = st.history()
    assert h["stamp"] == ix["stamp"]
    assert st.history(since=h["stamp"], session="s1") == {"unchanged": True, "stamp": h["stamp"]}
    st.post(S.USER, tid, "more")
    fresh = st.index(since=ix["stamp"])
    assert "unchanged" not in fresh and fresh["stamp"] != ix["stamp"]
    assert "unchanged" not in st.history(since=h["stamp"])
    # A bad filter is refused whatever the stamp says.
    with pytest.raises(S.ThreadError):
        st.index(status="nope", since=fresh["stamp"])


def test_t13_mentions_are_the_at_tokens_of_a_body():
    """claunch-p9wes.1.1: the store reads the tokens only; who they route to
    is the route's call."""
    body = "@s1319 @s1287 이 부분 리뷰해줘"
    assert S.parse_mentions(body) == ["s1319", "s1287"]
    assert S.parse_mentions("@all 확인 부탁") == [S.MENTION_ALL] == ["all"]
    assert S.parse_mentions("@s2 @s2 두 번 적어도 한 번") == ["s2"]      # once each, in order
    assert S.parse_mentions("mail bob@example.com, grep x@y") == []      # an address is not a mention
    assert S.parse_mentions("@s1109. 그리고 @s29-egr6y,") == ["s1109", "s29-egr6y"]
    assert S.parse_mentions("@ s1109") == []                            # a space ends the name
    assert S.parse_mentions("@") == [] and S.parse_mentions(None) == []
    # claunch-lzqdw: code is prose about a mention, not a mention. A name
    # written as an example routed real messages to it (the reply that
    # quoted ``@s3`` in an explanation reached nobody, and the route
    # reported `unknown_mentions: ["s3"]` for words meant as illustration).
    assert S.parse_mentions("`@s2` 코드 안") == []                       # inline code is not a mention
    assert S.parse_mentions("```\n@s2\n```\n@s1") == ["s1"]             # nor is a fenced block
    assert S.parse_mentions("~~~\n@s3\n~~~") == []


def test_t13b_the_user_mention_is_a_token_like_any_other():
    """claunch-ikcvw: ``@user`` names the person reading the thread, not a
    session; the store still only reads the token and the route decides that
    it adds no target."""
    assert S.MENTION_USER == "user"
    assert S.parse_mentions("@user 이건 사용자에게만") == [S.MENTION_USER]
    assert S.parse_mentions("@user @all") == ["user", "all"]
    assert S.parse_mentions("@users 는 이름이 다르다") == ["users"]


def test_t14_a_forked_thread_seats_its_guest_in_the_same_write(st):
    """claunch-uaxp8: the owner of a forked thread does not exist yet when the
    thread is written, so ``open(guest=...)`` writes the thread and the
    origin's guest seat together; and the rollback of a refused fork takes
    exactly the thread it wrote, not everything the owner has."""
    res = st.open(S.USER, "s1-qf1", "Side topic", "why?", guest="s1")
    tid = res["thread"]["id"]
    assert [g["session"] for g in res["thread"]["guests"]] == ["s1"]
    assert st.list("s1")["guest_threads"][0]["id"] == tid
    assert [t["id"] for t in st.list("s1-qf1")["threads"]] == [tid]
    # The invitations the store refuses are refused here too, before anything
    # is written.
    with pytest.raises(S.ThreadError):
        st.open(S.USER, "s2", "own guest", guest="s2")
    with pytest.raises(S.ThreadError):
        st.open(S.USER, "s2", "operator guest", guest=S.operator_owner("op1"))
    assert st.list("s2")["threads"] == []
    # A second thread under the same owner survives the first one's rollback.
    other = st.open(S.USER, "s1-qf1", "Kept")["thread"]["id"]
    st.delete_thread(tid)
    with pytest.raises(S.NotFound):
        st.get(tid)
    assert [t["id"] for t in st.list("s1-qf1")["threads"]] == [other]
    assert st.list("s1")["guest_threads"] == []


def test_t15_a_resend_and_a_revert_mark_the_user_message(st, monkeypatch):
    """claunch-tpbqz: ``record_delivery`` appends every resend's stamp to the
    message's ``data.resent_at`` and sets ``data.reverted_at`` at the first
    revert only; both refuse a message that is not the user's."""
    res = st.open(S.USER, "s1", "Lost on the way", "전달이 유실됐다")
    tid = res["thread"]["id"]
    seq = res["message"]["seq"]
    stamps = iter(["2026-10-29T11:00:00+00:00", "2026-10-29T11:01:00+00:00",
                   "2026-10-29T11:02:00+00:00"])
    monkeypatch.setattr(S, "_now", lambda: next(stamps, "2026-10-29T11:03:00+00:00"))

    again = st.record_delivery("s1", seq, resent=True)
    assert again["data"]["resent_at"] == ["2026-10-29T11:00:00+00:00"]
    assert "reverted_at" not in again["data"]
    # The thread counts the mark as activity: the page's stamp moves.
    assert st.get(tid)["updated_at"] == "2026-10-29T11:00:00+00:00"

    back = st.record_delivery("s1", seq, resent=True, reverted=True)
    assert back["data"]["resent_at"] == ["2026-10-29T11:00:00+00:00",
                                         "2026-10-29T11:01:00+00:00"]
    assert back["data"]["reverted_at"] == "2026-10-29T11:01:00+00:00"
    # Reverting twice does not move the mark; resends keep appending.
    again2 = st.record_delivery("s1", seq, resent=True, reverted=True)
    assert again2["data"]["reverted_at"] == "2026-10-29T11:01:00+00:00"
    assert again2["data"]["resent_at"][-1] == "2026-10-29T11:02:00+00:00"

    # Only a user's message can be resent or reverted.
    st.post("s1", tid, "답장")
    agent_seq = st.read(tid)["messages"][-1]["seq"]
    with pytest.raises(S.Forbidden):
        st.record_delivery("s1", agent_seq, resent=True)
    with pytest.raises(S.NotFound):
        st.record_delivery("s1", agent_seq + 1000, resent=True)


# -- a quick-fork's copy (claunch-yydhs) ---------------------------------- #

def test_copy_session_carries_open_threads_and_their_messages(st):
    res = st.open(S.USER, "s1", "Base branch", "어느 브랜치로 갈까")
    tid = res["thread"]["id"]
    st.post("s1", tid, "master로 간다")
    closed = st.open("s1", "s1", "Done topic", "끝난 이야기")
    st.set_status("s1", closed["thread"]["id"], "closed")

    assert st.copy_session("s1", "s1-qf1") == 1
    copies = st.list("s1-qf1")["threads"]
    assert [t["title"] for t in copies] == ["Base branch"]
    copy = st.read(copies[0]["id"])
    assert [m["author"] for m in copy["messages"]] == ["user", "agent"]
    assert [m["body"] for m in copy["messages"]] == ["어느 브랜치로 갈까", "master로 간다"]
    assert copies[0]["id"] != tid
    # a copy is history: none of it is the copy's unread input
    assert st.list("s1-qf1")["threads"][0]["agent_unread"] == 0
    # the source keeps its thread and the copied one is separate
    assert st.get(tid)["session"] == "s1"

    assert st.copy_session("nobody", "x") == 0


def test_a_message_has_an_id_and_a_reply_names_one(st):
    """claunch-vkkmp: every message carries a store-wide id, and a reply holds
    the id of the message it answers -- one that names no message of the
    thread is refused."""
    tid = st.open("s1", "s1", "Deploy plan", "first")["thread"]["id"]
    other = st.open("s1", "s1", "Other")["thread"]["id"]
    first = st.read(tid)["messages"][0]
    assert re.fullmatch(r"m-[0-9a-f]{8}", first["id"]) and "reply_to" not in first

    reply = st.post("s1", tid, "second", reply_to=first["id"])["message"]
    assert reply["reply_to"] == first["id"] and reply["id"] != first["id"]
    # every id in the store is distinct
    ids = [m["id"] for m in st.read(tid)["messages"]] + [m["id"] for m in st.read(other)["messages"]]
    assert len(ids) == len(set(ids)) == 2

    # a seq names the same message, for a caller that holds one
    by_seq = st.post("s1", tid, "third", reply_to=first["seq"])["message"]
    assert by_seq["reply_to"] == first["id"]

    # a reply to a message of another thread, or to nothing, is refused
    with pytest.raises(S.NotFound):
        st.post("s1", tid, "x", reply_to=st.read(other)["messages"][0]["id"] if st.read(other)["messages"]
                else "m-00000000")
    with pytest.raises(S.NotFound):
        st.post("s1", tid, "x", reply_to="m-00000000")
    with pytest.raises(S.NotFound):
        st.post("s1", tid, "x", reply_to="not-an-id")

    assert st.by_mid(tid, first["id"])["seq"] == first["seq"]
    assert st.by_mid(other, first["id"]) is None


def test_by_mids_answers_what_by_mid_answers(st):
    """claunch-jh22y: the batch read is the same answer as one read per id --
    the thread is part of the statement, an id of another thread is missing,
    an id that is not a message id (a ``seq`` written as digits) is missing,
    and a chunk boundary does not lose or cross anything."""
    a = st.open("s1", "s1", "A", "a0")["thread"]["id"]
    b = st.open("s1", "s1", "B", "b0")["thread"]["id"]
    first = st.read(a)["messages"][0]
    for i in range(1, 5):
        st.post("s1", a, f"a{i}")
    elsewhere = st.read(b)["messages"][0]

    ids = [m["id"] for m in st.read(a)["messages"]]
    batch = st.by_mids(a, ids)
    assert set(batch) == set(ids)
    for mid in ids:
        assert batch[mid] == st.by_mid(a, mid)

    # the thread is the boundary: another thread's message is not found here
    assert st.by_mids(a, [elsewhere["id"]]) == {} and st.by_mid(a, elsewhere["id"]) is None
    # a seq written as digits resolved nothing before and resolves nothing now
    assert st.by_mids(a, [str(first["seq"]), "999999"]) == {}
    assert st.by_mid(a, str(first["seq"])) is None
    # unknown ids are simply absent
    assert st.by_mids(a, ["m-00000000", None, ""]) == {}

    # more than one chunk's worth of ids: the real ones are found wherever
    # they fall, including the two sides of a chunk boundary
    pad = [f"m-{i:08x}" for i in range(4)]
    ids = [first["id"], *pad, *(m["id"] for m in st.read(a)["messages"][1:])]
    while len(ids) < S._MID_CHUNK + 3:
        ids.append(f"m-{len(ids):08x}")
    found = st.by_mids(a, ids)
    assert set(found) == {m["id"] for m in st.read(a)["messages"]}
    assert found[first["id"]]["body"] == first["body"]


def test_a_thread_records_the_message_it_was_started_from(st):
    """claunch-vkkmp.1.1.1: ``open(quote=...)`` writes the source message onto
    the thread -- not onto a bubble, so a thread opened with no first message
    still says where it came from -- and a quote that names nothing is
    refused before anything is written."""
    tid = st.open("s1", "s1", "이어서", None, quote={"thread": "th-0", "id": "m-11110000",
                                                    "who": "s2", "text": "여기서 시작합니다"})["thread"]["id"]
    opened = st.get(tid)
    assert opened["quote"]["id"] == "m-11110000" and opened["quote"]["thread"] == "th-0"
    assert opened["quote"]["text"] == "여기서 시작합니다"
    # no first message: the quote is the thread's, so it is still there
    assert st.read(tid)["messages"] == []

    # a thread opened without one says nothing
    plain = st.open("s1", "s1", "그냥 쓰레드")["thread"]
    assert plain["quote"] is None

    # the malformed ones are refused, and neither thread is written
    with pytest.raises(S.ThreadError):
        st.open("s1", "s1", "이름 없음", None, quote={"id": "m-11110000"})
    with pytest.raises(S.ThreadError):
        st.open("s1", "s1", "출처 없음", None, quote={"thread": "th-0"})
    with pytest.raises(S.ThreadError):
        st.open("s1", "s1", "객체 아님", None, quote="th-0")
    assert [t["title"] for t in st.list("s1")["threads"]].count("이름 없음") == 0


def test_a_v7_database_gains_the_quote_column(tmp_path):
    """claunch-vkkmp.1.1.1: a threads table written before the quote existed
    is altered in place (a column, not a rebuild), and its rows come back
    with ``quote`` None."""
    import sqlite3

    path = tmp_path / "threads.sqlite3"
    db = sqlite3.connect(path)
    db.executescript("""
      CREATE TABLE threads (
        id TEXT PRIMARY KEY, session TEXT NOT NULL, title TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open', opened_by TEXT NOT NULL,
        last_seq INTEGER NOT NULL DEFAULT 0, agent_read INTEGER NOT NULL DEFAULT 0,
        user_read INTEGER NOT NULL DEFAULT 0, user_read_at TEXT, qa TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
      INSERT INTO threads (id, session, title, opened_by, created_at, updated_at)
        VALUES ('th-old', 's1', '예전 쓰레드', 'user', '2026-11-01T00:00:00+00:00',
                '2026-11-01T00:00:00+00:00');
    """)
    db.execute("PRAGMA user_version = 7")
    db.commit()
    db.close()

    store = S.ThreadStore(path)
    old = store.get("th-old")
    assert old["title"] == "예전 쓰레드" and old["quote"] is None
    tid = store.open("s1", "s1", "새 쓰레드", "말", quote={"thread": "th-old", "id": "m-00000001"})["thread"]["id"]
    assert store.get(tid)["quote"]["thread"] == "th-old"


def test_a_forked_thread_copies_replies_onto_its_own_ids(st):
    """claunch-vkkmp: a copy's messages get fresh ids and its replies point
    at the copy's ids -- naming an origin message never reaches the copy."""
    tid = st.open("s1", "s1", "Plan", "first")["thread"]["id"]
    first = st.read(tid)["messages"][0]
    st.post("s1", tid, "second", reply_to=first["id"])

    assert st.copy_session("s1", "s2") == 1
    copied = st.read(st.list("s2")["threads"][0]["id"])["messages"]
    assert [m["body"] for m in copied] == ["first", "second"]
    assert copied[0]["id"] != first["id"]
    assert copied[1]["reply_to"] == copied[0]["id"]


def test_t16_the_persons_read_position_moves_only_for_the_panel(st):
    """th-e526d4: the dashboard's thread panel is where the person reads a
    thread, and the timeline closes what they have now seen. That read moves
    ``user_read``; every other read of the same thread -- an agent's context
    fetch, the timeline's own thread page, a reader that did not ask to mark --
    leaves it where it was (user, m-8981dd85)."""
    opened = st.open(S.USER, "s1", "plan", "first")
    tid = opened["thread"]["id"]
    st.post("s1", tid, "second")
    assert st.read(tid)["thread"]["user_read"] == 0

    # a plain read is a look, not a read
    assert st.read(tid, reader="other")["thread"]["user_read"] == 0
    assert st.read(tid)["thread"]["user_read"] == 0

    marked = st.read(tid, mark_read=True)["thread"]
    assert marked["user_read"] == marked["last_seq"] == 2
    assert marked["user_read_at"]

    # paging back does not move the position backwards
    st.read(tid, after=0, limit=1, mark_read=True)
    assert st.read(tid)["thread"]["user_read"] == 2

    st.post("s1", tid, "third")
    assert st.read(tid)["thread"]["user_read"] == 2, "a new message is not read yet"
    assert st.read(tid, after=2, mark_read=True)["thread"]["user_read"] == 3


def test_t16b_the_persons_unread_count_is_the_stored_position(st):
    """claunch-8aw16.6: the list panel marks and filters by what the person
    has not read, and it must not recompute that from clocks or render order.
    The count is the rows after the stored ``user_read`` that the person did
    not write, so the person's own messages are never unread and the mark
    goes away exactly when the mark-read read moves the position."""
    opened = st.open(S.USER, "s1", "plan", "first")
    tid = opened["thread"]["id"]
    st.post("s1", tid, "the agent answers")
    st.post(S.USER, tid, "and the person types too")

    row = next(t for t in st.index()["threads"] if t["id"] == tid)
    assert row["user_unread"] == 1, "the agent's answer is unread; the person's own is not"
    assert row["user_read"] == 0

    listed = next(t for t in st.list("s1")["threads"] if t["id"] == tid)
    assert listed["user_unread"] == 1, "the session's own list answers the same count"

    # The panel's read is the only thing that moves the position, so it is the
    # only thing that clears the mark.
    marked = st.read(tid, mark_read=True)["thread"]
    assert marked["user_unread"] == 0
    assert marked["user_read"] == marked["last_seq"]
    assert next(t for t in st.index()["threads"] if t["id"] == tid)["user_unread"] == 0

    # a new agent message is unread again, and only that one
    st.post("s1", tid, "one more")
    assert next(t for t in st.index()["threads"] if t["id"] == tid)["user_unread"] == 1


def test_t16c_a_marking_read_says_where_the_person_stood(st):
    """claunch-8aw16.6, from the reviewer's measurement: the answer that marks
    a thread read carries the cursor already moved, so `seq > user_read` can
    never mark a message. The answer therefore carries ``user_read_before`` --
    where the person stood when the read started -- and a read that moved
    nothing leaves the key out, so a page can tell "nothing marked" from
    "marked, and this is what was unread". The stamp moves too: the page draws
    a per-row unread mark, so a read that clears one has to be a change it
    sees (the reviewer's second measurement)."""
    opened = st.open(S.USER, "s1", "plan", "first")
    tid = opened["thread"]["id"]
    st.post("s1", tid, "the agent answers")
    st.post(S.USER, tid, "and the person types too")

    was = st.stamp()
    marked = st.read(tid, mark_read=True)["thread"]
    assert marked["user_read"] == marked["last_seq"] == 3
    assert marked["user_read_before"] == 0, "the answer says where the read started"
    assert st.stamp() != was, "a read the page draws a mark from is a change the page sees"

    # A read with nothing to mark leaves the key out entirely.
    looked = st.read(tid)["thread"]
    assert "user_read_before" not in looked
    # And so does a marking read that had already reached the end.
    assert "user_read_before" not in st.read(tid, mark_read=True)["thread"]


def test_t17_each_read_keeps_the_position_and_the_moment_it_reached(st):
    """claunch-ue1q6.3.1: the timeline closes a thread report when the person's
    reading reaches it, so it needs the moment EACH read reached a position --
    ``user_read_at`` alone is only the latest. A single first-read time is not
    enough either: a report written after the first read would be closed at a
    time before it existed (the rework a reviewer measured)."""
    tid = st.open(S.USER, "s1", "plan", "first")["thread"]["id"]
    st.post("s1", tid, "second")
    marked = st.read(tid, mark_read=True)["thread"]
    first = marked["user_read_at"]
    assert marked["user_reads"] == [{"seq": 2, "at": first}], "one row per read position"

    st.post("s1", tid, "third")
    # the read clock has millisecond resolution: read again far enough apart that
    # "the first row did not move" can be told from "it was the same moment"
    time.sleep(0.02)
    again = st.read(tid, after=2, mark_read=True)["thread"]
    assert again["user_read"] == 3
    assert again["user_read_at"] > first, "a later read moves the latest-read time"
    assert again["user_reads"] == [{"seq": 2, "at": first}, {"seq": 3, "at": again["user_read_at"]}], \
        "the earlier row keeps its own moment"

    # a look that does not mark adds no row
    st.post("s1", tid, "fourth")
    looked = st.read(tid)["thread"]
    assert looked["user_reads"] == again["user_reads"]
    assert looked["user_read_at"] == again["user_read_at"]


def test_t17_one_read_writes_one_moment_to_both_rows(st):
    """claunch-0q62b: a read that marks writes ``user_read_at`` and its
    ``thread_reads`` row from one clock reading. SQLite fixes 'now' within one
    statement only, so two statements that each asked for it disagreed by a
    millisecond when they straddled one (a sweep saw ...17.464Z against
    ...17.463Z). The clock here moves on every call, so a second reading can
    never pass for the first."""
    tid = st.open(S.USER, "s1", "plan", "first")["thread"]["id"]
    st.post("s1", tid, "second")
    ticks = itertools.count()
    with st._connect() as conn:
        # an application function of the same name overrides SQLite's own
        conn.create_function(
            "strftime", 2, lambda fmt, when: "2026-11-22T00:00:00.%03dZ" % next(ticks))
    marked = st.read(tid, mark_read=True)["thread"]
    assert marked["user_reads"] == [{"seq": 2, "at": marked["user_read_at"]}]
    assert next(ticks) == 1, "the read asked the clock exactly once"


def test_t18_a_database_without_the_read_log_takes_the_only_pair_it_has(tmp_path):
    """A thread database written before the read log has one read position and
    one time. The migration seeds a row from them, so the reports already
    closed in the timeline do not lose the moment they closed."""
    import sqlite3
    path = tmp_path / "threads.sqlite3"
    st = S.ThreadStore(path)
    tid = st.open(S.USER, "s1", "plan", "first")["thread"]["id"]
    st.post("s1", tid, "second")
    st.read(tid, mark_read=True)
    with sqlite3.connect(str(path)) as raw:
        raw.execute("DROP TABLE thread_reads")
        raw.execute("UPDATE threads SET user_read_at = '2026-11-15T10:00:00.000Z'")

    again = S.ThreadStore(path)
    row = again.read(tid)["thread"]
    assert row["user_reads"] == [{"seq": 2, "at": "2026-11-15T10:00:00.000Z"}]
    with sqlite3.connect(str(path)) as raw:
        tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "thread_reads" in tables, "opening the store puts the table back"


# -- T16 a guest's default window (claunch-2ybw3.10) -------------------------

def _guest_thread(st, n):
    """A thread of ``n`` user messages with guest s2, which has read nothing."""
    tid = st.open(S.USER, "s1", "Review")["thread"]["id"]
    st.invite("s1", tid, "s2")
    for i in range(n):
        st.post(S.USER, tid, f"m{i + 1}")
    return tid


def _unread(st, tid, reader="s2"):
    return st.read(tid, reader=reader, unread=True, context=5, tail=10, limit=50)


def test_t16_a_guest_first_window_is_the_newest_tail(st):
    tid = _guest_thread(st, 12)
    doc = _unread(st, tid)
    assert [m["body"] for m in doc["messages"]] == [f"m{i}" for i in range(3, 13)]
    assert doc["window"] == {"kind": "tail", "context": 0, "unread": 10}
    assert doc["has_older"] is True and doc["more"] is False
    assert doc["thread"]["guest"] == {"read_seq": 12}        # read to the end


def test_t16_the_window_starts_after_the_guests_read_position(st):
    """read_seq = k, then N > 10 more: k+1 onwards with the 5 before."""
    tid = _guest_thread(st, 8)
    st.read(tid, reader="s2", after=0, limit=8)               # k = 8
    for i in range(9, 24):                                    # N = 15
        st.post(S.USER, tid, f"m{i}")
    doc = _unread(st, tid)
    assert [m["body"] for m in doc["messages"]] == [f"m{i}" for i in range(4, 24)]
    assert doc["window"] == {"kind": "unread", "context": 5, "unread": 15}
    assert doc["has_older"] is True and doc["more"] is False
    assert doc["thread"]["guest"]["read_seq"] == 23           # moved to the last message
    again = _unread(st, tid)                                  # nothing unread: the context alone
    assert [m["body"] for m in again["messages"]] == [f"m{i}" for i in range(19, 24)]
    assert again["window"]["unread"] == 0


def test_t16_a_long_unread_run_is_cut_at_the_limit_and_resumed(st):
    """60 unread: the first window stops at 50 and leaves the position there,
    so the next one carries the remaining 10 -- none skipped, none twice."""
    tid = _guest_thread(st, 3)
    _unread(st, tid)                                          # read_seq 3
    for i in range(4, 64):
        st.post(S.USER, tid, f"m{i}")
    first = _unread(st, tid)
    assert first["window"] == {"kind": "unread", "context": 3, "unread": 50}
    assert first["more"] is True and first["thread"]["guest"]["read_seq"] == 53
    second = _unread(st, tid)
    unread = [m["body"] for m in second["messages"]][second["window"]["context"]:]
    assert unread == [f"m{i}" for i in range(54, 64)] and second["more"] is False
    seen = [m["body"] for m in first["messages"]][3:] + unread
    assert seen == [f"m{i}" for i in range(4, 64)]


def test_t16_a_guest_reply_does_not_skip_what_came_before_it(st):
    """The guest reads, two messages arrive, it answers: those two are still
    unread in its next window. With nothing unread its own post counts as
    read, as before."""
    tid = _guest_thread(st, 4)
    _unread(st, tid)                                          # read_seq 4
    st.post(S.USER, tid, "u1")
    st.post("s1", tid, "o1")
    st.post("s2", tid, "my reply")
    assert st.list("s2")["guest_threads"][0]["guest"]["unread"] == 2
    doc = _unread(st, tid)
    assert [m["body"] for m in doc["messages"]][-3:] == ["u1", "o1", "my reply"]
    assert doc["window"]["unread"] == 3
    st.post("s2", tid, "one more")                            # read everything: its own post is read
    assert st.read(tid, reader="s2", unread=True, context=0, limit=50)["messages"] == []


def test_t16_the_owner_path_is_unchanged(st):
    """The owner's read and write positions keep their rules; the guest field
    is only on a guest's read."""
    tid = _guest_thread(st, 3)
    st.post("s1", tid, "answer")                              # the owner's post moves agent_read
    assert st.get(tid)["agent_read"] == 4
    st.post(S.USER, tid, "next")
    doc = st.read(tid, reader="s1", after=4)
    assert [m["body"] for m in doc["messages"]] == ["next"] and "window" not in doc
    assert "guest" not in doc["thread"] and doc["thread"]["agent_read"] == 5
    assert "guest" not in st.read(tid)["thread"]                  # nor on the user's read


def test_t16_a_non_guest_unread_read_is_the_tail_and_moves_nothing(st):
    tid = _guest_thread(st, 12)
    doc = _unread(st, tid, reader="s9")
    assert len(doc["messages"]) == 10 and "guest" not in doc["thread"]
    assert st.list("s2")["guest_threads"][0]["guest"]["unread"] == 12


# -- mute (claunch-1a6ol) ----------------------------------------------------


def test_a_v8_database_gains_the_muted_column_with_every_row_off(tmp_path):
    """claunch-1a6ol: a threads table written before ``muted`` existed is
    altered in place, and every row it already held comes back not muted."""
    import sqlite3

    path = tmp_path / "threads.sqlite3"
    db = sqlite3.connect(path)
    db.executescript("""
      CREATE TABLE threads (
        id TEXT PRIMARY KEY, session TEXT NOT NULL, title TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open', opened_by TEXT NOT NULL,
        last_seq INTEGER NOT NULL DEFAULT 0, agent_read INTEGER NOT NULL DEFAULT 0,
        user_read INTEGER NOT NULL DEFAULT 0, user_read_at TEXT, qa TEXT, quote TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
      INSERT INTO threads (id, session, title, opened_by, created_at, updated_at)
        VALUES ('th-old', 's1', '예전 쓰레드', 'user', '2026-11-01T00:00:00+00:00',
                '2026-11-01T00:00:00+00:00');
    """)
    db.execute("PRAGMA user_version = 8")
    db.commit()
    db.close()

    store = S.ThreadStore(path)
    assert store.get("th-old")["muted"] is False
    with sqlite3.connect(str(path)) as raw:
        assert raw.execute("SELECT muted FROM threads WHERE id = 'th-old'").fetchone()[0] == 0
        assert raw.execute("PRAGMA user_version").fetchone()[0] == S.SCHEMA_VERSION == 16


def test_open_takes_muted_and_set_muted_turns_it_both_ways(st):
    plain = st.open(S.USER, "s1", "plain")["thread"]
    quiet = st.open("s1", "s1", "quiet", muted=True)["thread"]
    assert plain["muted"] is False and quiet["muted"] is True
    stamp = st.get(quiet["id"])["updated_at"]
    assert st.set_muted(S.USER, quiet["id"], False)["thread"]["muted"] is False
    assert st.set_muted("s1", quiet["id"], True)["thread"]["muted"] is True
    # Muting is not conversation activity: the thread does not move up the list.
    assert st.get(quiet["id"])["updated_at"] == stamp
    with pytest.raises(S.Forbidden):
        st.set_muted("s2", quiet["id"], False)


def test_rail_marks_a_muted_threads_replies_no_notice_except_asks_and_user_mentions(st):
    """The rail keeps every reply (the pill and observer read them as unread)
    and says per reply whether a card goes up (user decision D1)."""
    loud = st.open("s1", "s1", "loud")["thread"]["id"]
    quiet = st.open("s1", "s1", "quiet", muted=True)["thread"]["id"]
    a = st.post("s1", loud, "report")["message"]["seq"]
    b = st.post("s1", quiet, "report")["message"]["seq"]
    c = st.post("s1", quiet, "decide please", kind="ask")["message"]["seq"]
    d = st.post("s1", quiet, "@user take a look")["message"]["seq"]
    e = st.post("s1", quiet, "mail user@example.com")["message"]["seq"]
    got = {r["seq"]: r["notify"] for r in st.rail()["sessions"]["s1"]["replies"]}
    assert got == {a: True, b: False, c: True, d: True, e: False}
    # Unmuted, the next reply puts up a card again.
    st.set_muted(S.USER, quiet, False)
    f = st.post("s1", quiet, "after unmute")["message"]["seq"]
    assert {r["seq"]: r["notify"] for r in st.rail()["sessions"]["s1"]["replies"]}[f] is True


def test_reply_notifies_rule():
    assert S.reply_notifies(0, "message", "x") is True
    assert S.reply_notifies(1, "message", "x") is False
    assert S.reply_notifies(1, "ask", "x") is True
    assert S.reply_notifies(1, "message", "see @user") is True
    assert S.reply_notifies(1, "message", "see @s7388") is False


def test_parent_channel_is_muted_only_when_new(st):
    """D2: open_for_parent applies ``muted`` to a new channel; a reused one
    keeps what the person set -- and a closed one stays closed with that
    setting (claunch-8aw16.16.1: the parent's call reopens nothing)."""
    first = st.open_for_parent("p", "c", "plan", muted=True)
    tid = first["thread"]["id"]
    assert first["created"] and first["thread"]["muted"] is True
    st.set_muted(S.USER, tid, False)
    again = st.open_for_parent("p", "c", muted=True)
    assert not again["created"] and again["thread"]["muted"] is False
    st.set_status(S.USER, tid, "closed")
    reused = st.open_for_parent("p", "c", "ignored", "still there", muted=True)
    assert not reused["created"] and reused["thread"]["muted"] is False
    assert reused["thread"]["status"] == "closed" and reused["thread"]["new_posts"] == 1


def test_a_quick_fork_copy_keeps_muted(st):
    st.open("s1", "s1", "quiet", muted=True)
    assert st.copy_session("s1", "s1-qf1") == 1
    copy = st.list("s1-qf1")["threads"][0]
    assert copy["muted"] is True


def test_set_topic_records_the_summary_and_leaves_the_title_alone(st):
    """claunch-f9q9z: the agent's summary is a field of its own. The title the
    person gave the thread is not written by it, and the summary is not
    conversation activity -- the thread does not move up the list."""
    t = st.open(S.USER, "s1", "로그 형식")["thread"]
    stamp = t["updated_at"]
    set_ = st.set_topic("s1", t["id"], "  로그를 json으로 바꿀지 정하는 중\n둘째 줄  ")["thread"]
    assert set_["title"] == "로그 형식"
    assert set_["topic_summary"] == "로그를 json으로 바꿀지 정하는 중\n둘째 줄"
    assert set_["topic_by"] == S.AGENT and set_["topic_at"]
    again = st.get(t["id"])
    assert again["topic_summary"] == set_["topic_summary"] and again["updated_at"] == stamp
    listed = st.list("s1")["threads"][0]
    assert listed["topic_summary"] == set_["topic_summary"]
    # Renaming keeps the summary: they are two fields.
    renamed = st.rename(S.USER, t["id"], "로그 형식 v2")["thread"]
    assert renamed["title"] == "로그 형식 v2" and renamed["topic_summary"] == set_["topic_summary"]
    # The person may write one too, and it is labelled as theirs.
    by_user = st.set_topic(S.USER, t["id"], "사용자가 정리한 요약")["thread"]
    assert by_user["topic_by"] == S.USER
    # Empty clears it.
    cleared = st.set_topic("s1", t["id"], "")["thread"]
    assert cleared["topic_summary"] is None and cleared["topic_by"] is None and cleared["topic_at"] is None


def test_set_topic_refuses_other_sessions_and_long_text(st):
    tid = st.open("s1", "s1", "t")["thread"]["id"]
    with pytest.raises(S.Forbidden):
        st.set_topic("s2", tid, "남의 쓰레드")
    with pytest.raises(S.ThreadError):
        st.set_topic("s1", tid, "x" * (S.MAX_TOPIC + 1))
    with pytest.raises(S.NotFound):
        st.set_topic("s1", "th-nope", "x")


def test_a_previous_database_gains_the_topic_columns(tmp_path):
    """A threads table written before claunch-f9q9z is altered in place, and
    every row it held comes back with no summary."""
    import sqlite3

    path = tmp_path / "threads.sqlite3"
    db = sqlite3.connect(path)
    db.executescript("""
      CREATE TABLE threads (
        id TEXT PRIMARY KEY, session TEXT NOT NULL, title TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open', opened_by TEXT NOT NULL,
        last_seq INTEGER NOT NULL DEFAULT 0, agent_read INTEGER NOT NULL DEFAULT 0,
        user_read INTEGER NOT NULL DEFAULT 0, user_read_at TEXT, qa TEXT, quote TEXT,
        muted INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
      INSERT INTO threads (id, session, title, opened_by, muted, created_at, updated_at)
        VALUES ('th-old', 's1', '예전 쓰레드', 'user', 1, '2026-11-01T00:00:00+00:00',
                '2026-11-01T00:00:00+00:00');
    """)
    db.execute(f"PRAGMA user_version = {S.SCHEMA_VERSION - 1}")
    db.commit()
    db.close()
    old = S.ThreadStore(path).get("th-old")
    assert old["topic_summary"] is None and old["topic_by"] is None
    assert old["muted"] is True          # the earlier columns still hold
    assert old["title"] == "예전 쓰레드"


# -- guest briefs (claunch-c6uni) --------------------------------------------


def test_a_v11_guests_table_gains_the_brief_columns_read_as_the_reviewer(tmp_path):
    """A guests table written before briefs existed is altered in place; its
    guest reads as the reviewer role it always had, and can be rewritten."""
    import sqlite3

    path = tmp_path / "threads.sqlite3"
    S.ThreadStore(path)
    with sqlite3.connect(str(path)) as raw:
        raw.executescript("""
          DROP TABLE guests;
          CREATE TABLE guests (thread TEXT NOT NULL, session TEXT NOT NULL, invited_by TEXT NOT NULL,
              invited_at TEXT NOT NULL, read_seq INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (thread, session));
          INSERT INTO threads (id, session, title, opened_by, created_at, updated_at)
            VALUES ('th-old', 's1', 'Old', 'user', 't', 't');
          INSERT INTO guests VALUES ('th-old', 's2', 'user', 't', 0);
          PRAGMA user_version = 11;
        """)
    st = S.ThreadStore(path)
    g = st.get("th-old")["guests"][0]
    assert (g["brief"], g["preset"], g["role"], g["brief_by"]) == ("", "reviewer", "리뷰·조언", "")
    res = st.set_guest_brief(S.USER, "th-old", "s2", preset="investigator")
    assert res["changed"] is True and res["previous"]["preset"] == "reviewer"
    assert st.brief_of("th-old", "s2")["preset"] == "investigator"
    with sqlite3.connect(str(path)) as raw:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == S.SCHEMA_VERSION == 16


def test_a_v13_threads_table_gains_closed_seq_and_counts_nothing_new(tmp_path):
    """A threads table written before closing remembered where it stood is
    altered in place (claunch-8aw16.16). Its closed rows read `closed_seq` 0,
    so a thread closed before this version is not credited with the messages
    it already had: `new_posts` is 0 until something is said after a close
    this version recorded."""
    import sqlite3

    path = tmp_path / "threads.sqlite3"
    S.ThreadStore(path)
    with sqlite3.connect(str(path)) as raw:
        raw.executescript("""
          INSERT INTO threads (id, session, title, status, opened_by, last_seq, created_at, updated_at)
            VALUES ('th-old', 's1', 'Old', 'closed', 'user', 3, 't', 't');
          INSERT INTO messages (seq, thread, session, author, body, at)
            VALUES (1, 'th-old', 's1', 'user', 'one', 't'),
                   (2, 'th-old', 's1', 'agent', 'two', 't'),
                   (3, 'th-old', 's1', 'user', 'three', 't');
          PRAGMA user_version = 13;
        """)
        raw.execute("ALTER TABLE threads DROP COLUMN closed_seq")
    st = S.ThreadStore(path)
    row = st.get("th-old")
    assert row["closed_seq"] == 3 and row["new_posts"] == 0   # backfilled: nothing is "new" yet
    st.post("s1", "th-old", "after the close")          # an agent's post: kept, not reopened
    assert st.get("th-old")["status"] == "closed"
    assert st.get("th-old")["new_posts"] == 1           # counted from 0: every message is "after"
    with sqlite3.connect(str(path)) as raw:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == S.SCHEMA_VERSION == 16


def test_guest_brief_normalise_and_render():
    from claude_launcher.threads import guest_brief as B
    assert B.normalise(None, None) == ("", "")
    assert B.normalise("  mine  ", "") == ("mine", "custom")
    text, pid = B.normalise("", "investigator")
    assert pid == "investigator" and "{owner}" in text
    assert B.normalise("mine", "collaborator") == ("mine", "collaborator")
    for bad in (("", "custom"), ("", "boss"), ("x" * (B.MAX_BRIEF + 1), ""), (3, "")):
        with pytest.raises(B.BriefError):
            B.normalise(*bad)
    assert "reviewer and advisor only" in B.render("", "s1") and "s1 does the work" in B.render("", "s1")
    assert B.render("Help {owner}.", "s9") == "Help s9."
    assert B.label("", "") == "리뷰·조언" and B.label("", "x") == "직접 입력"


# -- the rail's since answer (claunch-ke84b) ----------------------------------

def _rail_age(st, session, at="2020-01-01T00:00:00+00:00"):
    """Move a session's threads out of the current second.

    The window is ``updated_at >=`` on purpose (a row written in the second
    the stamp was read must not be missed), so rows opened in that same second
    are re-sent too. A test that wants "only this session moved" ages the
    others first."""
    with sqlite3.connect(str(st.path)) as raw:
        raw.execute("UPDATE threads SET updated_at = ? WHERE session = ?", (at, session))


def test_the_rail_answer_carries_a_stamp_and_unchanged_costs_nothing(st):
    """The dashboard sends the stamp back and gets `unchanged` -- no rows --
    when nothing moved. Without `since` it gets every row, as it always did."""
    a = st.open(S.USER, "s1", "a", "hello")["thread"]["id"]
    st.open(S.USER, "s2", "b")
    _rail_age(st, "s2")
    first = st.rail()
    assert set(first["sessions"]) == {"s1", "s2"}
    assert first["partial"] is False and first["removed"] == []
    assert isinstance(first["stamp"], str) and first["stamp"]

    again = st.rail(since=first["stamp"])
    assert again == {"unchanged": True, "stamp": first["stamp"]}

    # A reply in s1 moves the stamp and names the session it moved in.
    sent = st.post("s1", a, "an answer")["message"]
    part = st.rail(since=first["stamp"])
    assert part["partial"] is True and part["removed"] == []
    assert set(part["sessions"]) == {"s1"}
    assert part["sessions"]["s1"]["agent_seq"] == sent["seq"]
    assert part["stamp"] != first["stamp"]
    # Re-sending a whole row makes applying it idempotent: the incremental
    # row is byte for byte the row a whole answer carries.
    whole = st.rail()["sessions"]["s1"]
    assert part["sessions"]["s1"] == whole


def test_the_rail_since_catches_the_same_second_a_stamp_was_read_in(st):
    """`updated_at` is stamped to the second, so a row written in the second
    the caller's stamp was read does not sort past it. The window is `>=`:
    sending that row once more costs nothing, missing it costs a poll."""
    tid = st.open(S.USER, "s1", "a", "hello")["thread"]["id"]
    mark = st.rail_mark()
    # The newest row's own stamp is exactly the watermark's `at`; a `>` window
    # would find nothing even though this session is the one that moved.
    assert mark["at"]
    assert st._rail_changed_since(mark, mark) == {"s1"}
    st.set_status(S.USER, tid, "closed")
    assert "s1" in st.rail(since=S._rail_token(mark))["sessions"]


def test_the_rail_since_new_thread_is_incremental_not_whole(st):
    """Opening a thread grows COUNT(threads). Only a shrink is a deletion --
    reading growth as one would make every new thread cost a whole answer."""
    st.open(S.USER, "s1", "a", "hello")
    first = st.rail()
    # Behind the stamp, so the window names the new thread and not this one.
    _rail_age(st, "s1", at="2020-01-01T00:00:00+00:00")
    st.open(S.USER, "s2", "b")
    part = st.rail(since=first["stamp"])
    assert part["partial"] is True
    assert set(part["sessions"]) == {"s2"}
    assert part["sessions"]["s2"]["open"] == 1


def test_the_rail_since_a_deletion_asks_for_the_whole_answer(st):
    """A deleted thread leaves no tombstone, so the caller cannot be told to
    drop one row: the answer goes whole and replaces its copy."""
    a = st.open(S.USER, "s1", "a", "hello")["thread"]["id"]
    st.open(S.USER, "s1", "b")
    st.open(S.USER, "s2", "c")
    first = st.rail()
    st.delete_thread(a)
    whole = st.rail(since=first["stamp"])
    assert whole["partial"] is False and set(whole["sessions"]) == {"s1", "s2"}
    assert whole["sessions"]["s1"]["open"] == 1


def test_the_rail_since_a_muting_asks_for_the_whole_answer(st):
    """Muting moves no `updated_at` ("muting is not activity") but it decides
    every reply's ``notify``, so no watermark names the rows it touched."""
    tid = st.open(S.USER, "s1", "a", "hello")["thread"]["id"]
    st.post("s1", tid, "an answer")
    first = st.rail()
    st.set_muted(S.USER, tid, True)
    whole = st.rail(since=first["stamp"])
    assert whole["partial"] is False
    assert whole["sessions"]["s1"]["replies"][0]["notify"] is False


def test_the_rail_since_a_foreign_token_asks_for_the_whole_answer(st):
    """A token this store cannot place (garbage, another daemon's store, a
    rebuilt database) is not evidence that nothing changed."""
    st.open(S.USER, "s1", "a", "hello")
    ahead = S._rail_token({"seq": 999999999, "at": "2999-01-01T00:00:00+00:00",
                           "threads": 1, "open": 1, "titles": 1, "muted": 0})
    for token in ("garbage", "not-a-mark", ahead, None):
        res = st.rail(since=token)
        assert res["partial"] is False and "unchanged" not in res
        assert set(res["sessions"]) == {"s1"}


def test_the_rail_since_an_operator_conversation_is_out_of_the_window(st):
    """Operator conversations are not a session's rail row (claunch-iw5i8.12.1):
    not in a whole answer, and not in the watermark either -- a message there
    is not news for any dashboard."""
    st.open(S.USER, "s1", "a", "hello")
    first = st.rail()
    op = "operator:" + str(S.USER)
    tid = st.open(S.USER, op, "op topic", "hello")["thread"]["id"]
    st.post(op, tid, "an operator answer")
    assert st.rail(since=first["stamp"]) == {"unchanged": True, "stamp": first["stamp"]}
    assert set(st.rail()["sessions"]) == {"s1"}


# -- work reports (claunch-z9bx5) ---------------------------------------------

WORK = {"heading": "나머지 진행 상황", "items": [
    {"title": "서기 장부 회귀", "state": "doing", "issue": "gds6-acsq", "sessions": ["s6451-dx"],
     "note": "코딩 중"},
    {"title": "메뉴 위계", "state": "landed"},
]}


def test_a_work_report_is_kept_as_data_and_repeated_as_text(st):
    """The card's rows live in ``data["work_report"]``; the body carries the
    author's lead and the same rows as markdown, so a reader that draws no
    card (a terminal block, a notice, thread_read) still gets the report."""
    tid = st.open(S.USER, "s1", "Status")["thread"]["id"]
    msg = st.post("s1", tid, " 메뉴 위계가 착지했습니다. ", work=WORK)["message"]
    assert msg["kind"] == "message"
    assert msg["data"] == {"work_report": {**WORK, "lead": "메뉴 위계가 착지했습니다."}}
    assert msg["body"] == (
        "메뉴 위계가 착지했습니다.\n\n"
        "**나머지 진행 상황** (2건)\n"
        "- [진행 중] 서기 장부 회귀 (gds6-acsq, s6451-dx) — 코딩 중\n"
        "- [착지됨] 메뉴 위계")
    # It reads back the same, and a report needs no lead: the card alone.
    assert st.read(tid)["messages"][-1]["data"] == msg["data"]
    bare = st.post("s1", tid, "", work={"items": [{"title": "x", "state": "todo"}]})["message"]
    assert bare["data"] == {"work_report": {"items": [{"title": "x", "state": "todo"}]}}
    assert bare["body"] == "**작업 현황** (1건)\n- [예정] x"


def test_a_work_report_normalises_its_rows():
    out = S.work_report({"items": [{"title": "  two\nlines  ", "state": "review", "issue": " claunch-z9bx5 ",
                                    "sessions": ["@s7502", "s7502", "s29@pcB"], "note": ""}]})
    assert out == {"items": [{"title": "two lines", "state": "review", "issue": "claunch-z9bx5",
                              "sessions": ["s7502", "s29@pcB"]}]}
    assert S.work_report(None) is None and S.work_report({}) is None


@pytest.mark.parametrize("work, says", [
    ([], "must be an object"),
    ({"items": []}, "non-empty list"),
    ({"items": [{"title": "x", "state": "todo"}] * (S.WORK_MAX_ITEMS + 1)}, "at most"),
    ({"items": [{"title": "x", "state": "coding"}]}, "state is one of"),
    ({"items": [{"title": "", "state": "todo"}]}, "title is required"),
    ({"items": [{"title": "x", "state": "todo", "issue": "not an id"}]}, "is not an issue id"),
    ({"items": [{"title": "x", "state": "todo", "sessions": "s1"}]}, "must be a list"),
    ({"items": [{"title": "x", "state": "todo", "sessions": ["a b"]}]}, "not a session name"),
    ({"items": [{"title": "x", "state": "todo", "owner": "s1"}]}, "has no field owner"),
    ({"items": [{"title": "x", "state": "todo"}], "rows": 1}, "has no field rows"),
    ({"items": [{"title": "x" * (S.WORK_MAX_TITLE + 1), "state": "todo"}]}, "at most"),
])
def test_a_malformed_work_report_is_refused_and_nothing_is_written(st, work, says):
    tid = st.open(S.USER, "s1", "Status")["thread"]["id"]
    with pytest.raises(S.ThreadError) as err:
        st.post("s1", tid, "lead", work=work)
    assert says in str(err.value)
    assert st.read(tid)["messages"] == []


def test_a_work_report_whose_text_form_is_too_long_is_refused_as_the_report(st):
    """Thirty rows at the title and note limits pass every field's check and
    come to more than a message body holds. The refusal names the report's
    text form, not a ``text`` the caller never sent, and nothing is written."""
    tid = st.open(S.USER, "s1", "Status")["thread"]["id"]
    work = {"items": [{"title": "t" * S.WORK_MAX_TITLE, "state": "doing",
                       "note": "n" * S.WORK_MAX_NOTE}] * S.WORK_MAX_ITEMS}
    assert S.work_report(work)["items"]
    with pytest.raises(S.ThreadError) as err:
        st.post("s1", tid, "", work=work)
    assert "work report as text is" in str(err.value) and str(S.MAX_BODY) in str(err.value)
    assert st.read(tid)["messages"] == []
    with pytest.raises(S.ThreadError):
        S.work_report_body("l" * S.MAX_BODY, S.work_report({"items": [{"title": "x", "state": "todo"}]}))


def test_a_work_report_is_a_plain_message(st):
    """It takes no kind or data of its own, and a message without ``work``
    is stored as it always was."""
    tid = st.open(S.USER, "s1", "Status")["thread"]["id"]
    with pytest.raises(S.ThreadError, match="plain message"):
        st.post("s1", tid, "x", work=WORK, data={"a": 1})
    plain = st.post("s1", tid, "just text")["message"]
    assert "data" not in plain and plain["body"] == "just text"


# -- shell request cards (claunch-ontps) ---------------------------------------

SHELL = {"session": "s1", "suggestion": "sh-0a1b2c", "text": "claunch daemon status", "why": "데몬  상태\n확인"}


def test_a_shell_request_is_kept_as_data_and_repeated_as_text(st):
    """The card's fields live in ``data["shell_request"]``; the body carries
    the author's lead and the same request as markdown for readers that draw
    no card (a terminal block, a notice, thread_read)."""
    tid = st.open(S.USER, "s1", "Run")["thread"]["id"]
    msg = st.post("s1", tid, " 확인이 필요합니다 ", shell=SHELL)["message"]
    assert msg["kind"] == "message"
    assert msg["data"] == {"shell_request": {"session": "s1", "suggestion": "sh-0a1b2c",
                                             "text": "claunch daemon status", "why": "데몬 상태 확인",
                                             "lead": "확인이 필요합니다"}}
    assert msg["body"].startswith("확인이 필요합니다\n\n**실행 요청** — `s1` 세션의 셸 (sh-0a1b2c)\n"
                                  "```sh\nclaunch daemon status\n```\n이유: 데몬 상태 확인\n")
    assert st.read(tid)["messages"][-1]["data"] == msg["data"]
    bare = st.post("s1", tid, "", shell={k: v for k, v in SHELL.items() if k != "why"})["message"]
    assert "lead" not in bare["data"]["shell_request"] and "why" not in bare["data"]["shell_request"]
    assert "이유:" not in bare["body"]


def test_a_shell_request_fence_outlasts_backticks_in_the_input():
    body = S.shell_request_text({"session": "s1", "suggestion": "sh-0a1b2c", "text": "echo ```x```"})
    assert "````sh\necho ```x```\n````" in body


@pytest.mark.parametrize("shell, says", [
    ("sh-0a1b2c", "must be an object"),
    ({**SHELL, "state": "pending"}, "has no field state"),
    ({**SHELL, "session": "s1@pcB"}, "session must be a session name"),
    ({**SHELL, "suggestion": "rm -rf /"}, "suggestion id"),
    ({**SHELL, "text": "  "}, "shell.text is required"),
    ({**SHELL, "text": "x" * 4097}, "at most 4096"),
    ({**SHELL, "why": "y" * 1001}, "at most 1000"),
])
def test_a_malformed_shell_request_is_refused_and_nothing_is_written(st, shell, says):
    tid = st.open(S.USER, "s1", "Run")["thread"]["id"]
    before = len(st.read(tid)["messages"])
    with pytest.raises(S.ThreadError, match=re.escape(says)):
        st.post("s1", tid, "lead", shell=shell)
    assert len(st.read(tid)["messages"]) == before


def test_a_shell_request_is_a_plain_message_and_not_a_work_report(st):
    tid = st.open(S.USER, "s1", "Run")["thread"]["id"]
    with pytest.raises(S.ThreadError, match="plain message"):
        st.post("s1", tid, "x", shell=SHELL, data={"a": 1})
    with pytest.raises(S.ThreadError, match="not both"):
        st.post("s1", tid, "x", shell=SHELL, work=WORK)
