"""The daemon clock that releases ``HOLD-UNTIL`` (claunch-wq4z6).

The clock runs against fakes: a dict per board stands for the listing and the
comments, and the writes and notices are recorded. Pinned here: the release is
written once, signed with the daemon author; a prerequisite closed without a
merge releases nothing and is told once; a plain ``HOLD:`` is never released;
a restart recovers a release it had missed; every board is watched; a hold
without a dependency still releases; comment reads are bounded and never block
the event loop.
"""

from __future__ import annotations

import asyncio
import time

from claude_launcher import hold_until as hu
from claude_launcher.daemon import hold_until_clock as hc

TIP = "c7ebf7ac"
MARK = f"HOLD-UNTIL: pre-1 merged @ {TIP} — wait for pre-1"


class FakeBoards:
    """boards: {name: {"issues": {id: issue}, "comments": {id: [comment]}}}"""

    def __init__(self, boards):
        self.boards = boards
        self.writes = []
        self.notices = []
        self.reads = 0
        self.delay = 0.0

    async def names(self):
        return list(self.boards)

    async def issues(self, board):
        b = self.boards[board]
        out = []
        for i in b["issues"].values():
            row = dict(i)
            row["comment_count"] = len(b["comments"].get(i["id"], []))
            out.append(row)
        return out

    async def comments(self, board, iid):
        self.reads += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        return list(self.boards[board]["comments"].get(iid, []))

    async def write(self, board, iid, text):
        self.writes.append((board, iid, text))
        self.boards[board]["comments"].setdefault(iid, []).append(
            {"author": hu.DAEMON_AUTHOR, "text": text, "created_at": "now"})
        self.boards[board]["issues"][iid]["updated_at"] = f"w{len(self.writes)}"

    def notify(self, board, issue, hold, kind, text):
        self.notices.append((board, issue["id"], kind))

    def clock(self, **kw):
        return hc.Clock(boards=self.names, issues=self.issues, comments=self.comments,
                        write=self.write, notify=self.notify, cfg={}, initial=0, **kw)


def board(prereq_status="open", close_reason=None, comments=None, deps=1):
    return {"issues": {
        "held-1": {"id": "held-1", "status": "in_progress", "assignee": "w1",
                   "title": "held", "updated_at": "t0", "dependency_count": deps},
        "pre-1": {"id": "pre-1", "status": prereq_status, "close_reason": close_reason,
                  "updated_at": "t0"}},
        "comments": {"held-1": comments if comments is not None else
                     [{"author": "w1", "text": MARK, "created_at": "t1"}]}}


def run(coro):
    return asyncio.run(coro)


def test_prerequisite_still_open_writes_nothing_and_lists_the_hold():
    fb = FakeBoards({"b": board()})
    clock = fb.clock()
    run(clock.pass_once())
    assert fb.writes == [] and fb.notices == []
    (row,) = clock.snapshot()["rows"]
    assert (row["state"], row["prereq"], row["tip"], row["by"]) == (hc.WAITING, "pre-1", TIP, "w1")


def test_merged_prerequisite_writes_one_release_signed_by_the_daemon_and_tells():
    fb = FakeBoards({"b": board("closed", "merged abc1234")})
    clock = fb.clock()
    run(clock.pass_once())
    assert fb.writes == [("b", "held-1",
                          f"CLEARED: hold @ {TIP} — pre-1 merged abc1234 (daemon)")]
    assert fb.notices == [("b", "held-1", "released")]
    run(clock.pass_once())                      # idempotent on the next pass
    assert len(fb.writes) == 1 and len(fb.notices) == 1
    comments = fb.boards["b"]["comments"]["held-1"]
    assert hu.unresolved(comments) == []        # and the gate reads it as released


def test_restart_recovers_a_release_the_previous_daemon_missed():
    fb = FakeBoards({"b": board("closed", "merged abc1234")})
    run(fb.clock().pass_once())                 # one daemon writes it
    again = fb.clock()                          # a new daemon remembers nothing
    run(again.pass_once())
    assert len(fb.writes) == 1                  # the comment on the board is the record
    fresh = FakeBoards({"b": board("closed", "merged abc1234")})
    run(fresh.clock().pass_once())              # a restart before any release was written
    assert len(fresh.writes) == 1


def test_prerequisite_closed_without_merge_releases_nothing_and_tells_once():
    fb = FakeBoards({"b": board("closed", "duplicate of pre-9")})
    clock = fb.clock()
    run(clock.pass_once())
    (b, iid, text), = fb.writes
    assert text.startswith(f"{hc.UNMERGED} @ {TIP}") and not text.startswith("CLEARED")
    assert fb.notices == [("b", "held-1", "unmerged")]
    run(clock.pass_once())
    run(fb.clock(notified=clock.notified).pass_once())   # also across a restart
    assert len(fb.writes) == 1 and len(fb.notices) == 1
    assert len(hu.unresolved(fb.boards["b"]["comments"]["held-1"])) == 1
    assert clock.snapshot()["rows"][0]["state"] == hc.UNMERGED_STATE


def test_plain_hold_is_listed_and_never_released():
    plain = [{"author": "lead", "text": "HOLD: wait for the user", "created_at": "t1"}]
    fb = FakeBoards({"b": board("closed", "merged abc1234", comments=plain)})
    clock = fb.clock()
    run(clock.pass_once())
    assert fb.writes == [] and fb.notices == []
    assert clock.snapshot()["rows"][0]["state"] == hc.PLAIN_HOLD


def test_hold_without_a_dependency_is_released_and_flagged():
    fb = FakeBoards({"b": board("closed", "merged abc1234", deps=0)})
    clock = fb.clock()
    run(clock.pass_once())
    assert len(fb.writes) == 1
    assert clock.snapshot()["rows"][0]["no_dep"] is True


def test_prerequisite_not_on_the_board_is_reported_and_not_released():
    b = board()
    del b["issues"]["pre-1"]
    fb = FakeBoards({"b": b})
    clock = fb.clock()
    run(clock.pass_once())
    assert fb.writes == []
    assert clock.snapshot()["rows"][0]["state"] == hc.MISSING


def test_every_board_is_watched_including_a_second_one():
    fb = FakeBoards({"claunch": board(), "gds6": board("closed", "merged 9999999")})
    run(fb.clock().pass_once())
    assert [w[0] for w in fb.writes] == ["gds6"]


def test_prerequisite_closing_later_needs_no_second_comment_read():
    fb = FakeBoards({"b": board()})
    clock = fb.clock()
    run(clock.pass_once())
    reads = fb.reads
    fb.boards["b"]["issues"]["pre-1"].update(status="closed", close_reason="merged abc1234")
    run(clock.pass_once())
    assert len(fb.writes) == 1
    # the close itself came from the listing; the one extra read is the re-check
    # of this issue's comments right before the write
    assert fb.reads == reads + 1


def test_unchanged_issues_are_not_reread():
    fb = FakeBoards({"b": board()})
    clock = fb.clock()
    run(clock.pass_once())
    run(clock.pass_once())
    assert fb.reads == 1


def test_reads_are_bounded_per_pass_and_the_rest_wait():
    boards = board()
    for n in range(10):
        boards["issues"][f"x{n}"] = {"id": f"x{n}", "status": "open", "updated_at": "t"}
        boards["comments"][f"x{n}"] = [{"author": "a", "text": "note", "created_at": "t"}]
    fb = FakeBoards({"b": boards})
    clock = fb.clock(max_reads=4)
    run(clock.pass_once())
    assert fb.reads == 4 and clock.snapshot()["unread"] == 7
    for _ in range(3):
        run(clock.pass_once())
    assert clock.snapshot()["unread"] == 0


def test_comment_reads_do_not_block_the_event_loop():
    boards = board()
    for n in range(8):
        boards["issues"][f"x{n}"] = {"id": f"x{n}", "status": "open", "updated_at": "t"}
        boards["comments"][f"x{n}"] = [{"author": "a", "text": "note", "created_at": "t"}]
    fb = FakeBoards({"b": boards})
    fb.delay = 0.05
    clock = fb.clock()
    ticks = []

    async def main():
        async def beat():
            for _ in range(10):
                ticks.append(time.monotonic())
                await asyncio.sleep(0.01)
        await asyncio.gather(clock.pass_once(), beat())

    run(main())
    gaps = [b - a for a, b in zip(ticks, ticks[1:])]
    assert max(gaps) < 0.05                    # the loop kept turning while reads waited


def test_a_failed_write_is_retried_on_the_next_pass():
    fb = FakeBoards({"b": board("closed", "merged abc1234")})
    original, calls = fb.write, []

    async def flaky(b, i, t):
        calls.append(t)
        if len(calls) == 1:
            raise RuntimeError("board locked")
        await original(b, i, t)

    fb.write = flaky
    clock = fb.clock()
    record = run(clock.pass_once())
    assert record["errors"] and fb.notices == []
    run(clock.pass_once())
    assert len(fb.boards["b"]["comments"]["held-1"]) == 2 and len(fb.notices) == 1


def test_disabled_clock_writes_nothing():
    fb = FakeBoards({"b": board("closed", "merged abc1234")})
    clock = hc.Clock(boards=fb.names, issues=fb.issues, comments=fb.comments, write=fb.write,
                     notify=fb.notify, cfg={"hold_until_clock": False}, initial=0)
    assert run(clock.pass_once())["skipped"]
    assert fb.writes == []


# --- the daemon wiring: who is told, and whether the user's card exists --------------


class _Sdef:
    def __init__(self, parent=""):
        self.parent = parent


class _Session:
    def __init__(self, parent="", exited=False):
        self.sdef, self.exited = _Sdef(parent), exited


class _Manager:
    def __init__(self, sessions):
        self.sessions = sessions

    def get(self, name):
        if name not in self.sessions:
            raise KeyError(name)
        return self.sessions[name]

    def list(self):
        return []


class _Outbox:
    def __init__(self):
        self.sent = []

    def send(self, key, session, kind, make):
        self.sent.append((session, kind, make()))


def _installed(tmp_path, sessions, threads=True):
    from claude_launcher.threads import store as S

    app = {"beads": object(), "manager": _Manager(sessions), "plan_outbox": _Outbox()}
    if threads:
        app["threads"] = S.ThreadStore(tmp_path / "threads.sqlite3")
    hc.install(app)
    clock = app["hold_until_clock"]
    return app, clock


def _hold():
    return hu.holds([{"author": "w1", "text": MARK, "created_at": "t"}])[0]


def _notify(app, clock):
    clock.notify("/repo", {"id": "held-1"}, _hold(), "released", "x")


def test_marker_author_is_told_when_live(tmp_path):
    app, clock = _installed(tmp_path, {"w1": _Session("lead")})
    _notify(app, clock)
    assert [(s, k) for s, k, _ in app["plan_outbox"].sent] == [("w1", "hold-until")]
    sent = app["plan_outbox"].sent[0][2]
    assert "held-1" in sent and TIP in sent
    assert sent.startswith("claunch-daemon:")


def test_parent_is_told_when_the_author_is_gone(tmp_path):
    app, clock = _installed(tmp_path, {"w1": _Session("lead", exited=True), "lead": _Session()})
    _notify(app, clock)
    assert [s for s, _, _ in app["plan_outbox"].sent] == ["lead"]


def test_user_gets_a_notice_card_when_nobody_is_live(tmp_path):
    app, clock = _installed(tmp_path, {"w1": _Session("lead", exited=True),
                                       "lead": _Session(exited=True)})
    _notify(app, clock)
    _notify(app, clock)                              # a repeat posts nothing new
    assert app["plan_outbox"].sent == []
    rail = app["threads"].rail()
    replies = [r for row in rail["sessions"].values() for r in row["replies"]]
    assert len(replies) == 1
    assert replies[0]["notify"] is True              # the dashboard puts up a card
    assert "held-1" in replies[0]["excerpt"] or "held-1" in replies[0]["title"]


def test_card_stands_when_the_authors_old_thread_is_closed_and_text_names_the_daemon(tmp_path):
    app, clock = _installed(tmp_path, {})        # the marker author is not a live session
    old = app["threads"].open("w1", "w1", "earlier work")["thread"]["id"]
    app["threads"].set_status("w1", old, "closed")
    _notify(app, clock)
    replies = [r for row in app["threads"].rail()["sessions"].values() for r in row["replies"]]
    assert [r["notify"] for r in replies] == [True]
    assert replies[0]["thread"] != old           # a new thread, so a closed one swallows nothing
    assert replies[0]["excerpt"].startswith("@user claunch-daemon:") \
        or replies[0]["excerpt"].startswith("claunch-daemon:")


def test_a_restart_does_not_raise_a_second_card_for_the_same_release(tmp_path):
    app, notice_clock = _installed(tmp_path, {})
    fb = FakeBoards({"b": board("closed", "merged abc1234")})
    first = hc.Clock(boards=fb.names, issues=fb.issues, comments=fb.comments, write=fb.write,
                     notify=notice_clock.notify, cfg={}, initial=0)
    run(first.pass_once())
    again = hc.Clock(boards=fb.names, issues=fb.issues, comments=fb.comments, write=fb.write,
                     notify=notice_clock.notify, cfg={}, initial=0)    # the restarted daemon
    run(again.pass_once())
    replies = [r for row in app["threads"].rail()["sessions"].values() for r in row["replies"]]
    assert len(replies) == 1 and len(fb.writes) == 1


def test_a_write_that_landed_but_errored_is_not_repeated_or_announced_twice():
    fb = FakeBoards({"b": board("closed", "merged abc1234")})
    original = fb.write

    async def lands_then_errors(b, i, text):
        await original(b, i, text)
        raise RuntimeError("timeout after the write landed")

    fb.write = lands_then_errors
    clock = fb.clock()
    assert run(clock.pass_once())["errors"]
    fb.write = original
    run(clock.pass_once())
    assert len(fb.boards["b"]["comments"]["held-1"]) == 2     # the marker and one release
    assert fb.notices == [("b", "held-1", "released")]        # the owed notice goes out once
    run(clock.pass_once())
    assert len(fb.notices) == 1


def test_a_release_written_without_a_notice_is_announced_once_after_restart():
    fb = FakeBoards({"b": board("closed", "merged abc1234")})
    seen = hc.MemoryNotified()
    first = fb.clock(notified=seen)
    first.notify = lambda *a: False                 # nobody could be told
    run(first.pass_once())
    assert len(fb.writes) == 1 and fb.notices == []
    assert [r["state"] for r in first.snapshot()["rows"]] == ["unnotified"]
    second = fb.clock(notified=seen)                # a restarted daemon
    run(second.pass_once())
    assert len(fb.writes) == 1                      # no second CLEARED
    assert fb.notices == [("b", "held-1", "released")]
    run(fb.clock(notified=seen).pass_once())        # and no third try
    assert len(fb.notices) == 1


def test_notified_log_survives_a_restart(tmp_path):
    path = tmp_path / "n.jsonl"
    hc.NotifiedLog(path).add("b|held-1|tip|released")
    assert hc.NotifiedLog(path).has("b|held-1|tip|released")
    assert not hc.NotifiedLog(path).has("b|held-2|tip|released")


def test_held_landings_endpoint_serves_the_clock_snapshot():
    import json
    from types import SimpleNamespace

    from claude_launcher.daemon import api

    fb = FakeBoards({"b": board()})
    clock = fb.clock()
    run(clock.pass_once())

    async def call(app):
        return json.loads((await api.h_beads_held_landings(SimpleNamespace(app=app))).body)

    got = run(call({"hold_until_clock": clock}))
    assert got["available"] is True
    assert [(r["issue"], r["state"]) for r in got["rows"]] == [("held-1", hc.WAITING)]
    assert run(call({})) == {"rows": [], "unread": 0, "at": None, "available": False}


def test_an_unmerged_prerequisite_costs_no_comment_read_after_the_note():
    fb = FakeBoards({"b": board("closed", "duplicate of pre-9")})
    clock = fb.clock()
    per_pass = []
    for _ in range(6):
        before = fb.reads
        run(clock.pass_once())
        per_pass.append(fb.reads - before)
    assert len(fb.writes) == 1
    assert per_pass[0] == 1 and per_pass[1] <= 1 and per_pass[2:] == [0, 0, 0, 0], per_pass


def test_an_unmerged_prerequisite_reads_once_right_after_a_restart_then_never():
    fb = FakeBoards({"b": board("closed", "duplicate of pre-9")})
    run(fb.clock().pass_once())                 # the note is written
    seen = hc.MemoryNotified()
    seen.add("b|held-1|" + TIP + "|unmerged")
    again = fb.clock(notified=seen)             # a restarted daemon remembers nothing else
    per_pass = []
    for _ in range(4):
        before = fb.reads
        run(again.pass_once())
        per_pass.append(fb.reads - before)
    assert per_pass == [1, 0, 0, 0], per_pass
    assert len(fb.writes) == 1 and len(fb.notices) == 1


# --------------------------------------------------------------------------- #
# scan state kept across a restart (claunch-wq4z6.2)
# --------------------------------------------------------------------------- #
def _extra_issue(fb, iid, n=1):
    fb.boards["b"]["issues"][iid] = {"id": iid, "status": "open", "title": iid,
                                     "updated_at": "t0"}
    fb.boards["b"]["comments"][iid] = [{"author": "x", "text": f"note {i}",
                                        "created_at": "t"} for i in range(n)]


def test_a_restarted_clock_reads_only_the_issues_that_changed(tmp_path):
    path = tmp_path / "scan.json"
    fb = FakeBoards({"b": board()})
    for i in range(5):
        _extra_issue(fb, f"o-{i}")
    run(fb.clock(scan_path=path).pass_once())
    assert fb.reads == 6 and path.exists()

    fb.boards["b"]["comments"]["o-3"].append({"author": "x", "text": "new", "created_at": "t"})
    fb.reads = 0
    again = fb.clock(scan_path=path)
    run(again.pass_once())
    assert fb.reads == 1                         # only o-3; held-1 and the rest are unchanged
    (row,) = again.snapshot()["rows"]            # the stored hold is listed on the first pass
    assert (row["issue"], row["state"]) == ("held-1", hc.WAITING)
    assert again.snapshot()["unread"] == 0


def test_a_hold_stored_before_the_restart_is_released_once_when_its_prerequisite_closed_meanwhile(tmp_path):
    path = tmp_path / "scan.json"
    fb = FakeBoards({"b": board()})
    run(fb.clock(scan_path=path).pass_once())
    fb.boards["b"]["issues"]["pre-1"].update(status="closed", close_reason="merged abc1234")
    again = fb.clock(scan_path=path)
    run(again.pass_once())
    run(again.pass_once())
    third = fb.clock(scan_path=path)
    run(third.pass_once())
    assert [w[2].startswith("CLEARED: hold @ " + TIP) for w in fb.writes] == [True]
    assert fb.notices == [("b", "held-1", "released")]


def test_a_missing_corrupt_or_foreign_version_file_reads_everything_again(tmp_path):
    path = tmp_path / "scan.json"
    for content in (None, "{not json", '{"version": 99, "issues": []}', "[]",
                    '{"version": 1, "issues": [{"board": "b"}]}'):
        fb = FakeBoards({"b": board()})
        _extra_issue(fb, "o-1")
        run(fb.clock(scan_path=path).pass_once())
        if content is None:
            path.unlink()
        else:
            path.write_text(content, encoding="utf-8")
        fb.reads = 0
        again = fb.clock(scan_path=path)
        run(again.pass_once())
        assert fb.reads == 2, content


def test_closed_and_vanished_issues_leave_the_file(tmp_path):
    import json

    path = tmp_path / "scan.json"
    fb = FakeBoards({"b": board()})
    _extra_issue(fb, "o-1")
    _extra_issue(fb, "o-2")
    clock = fb.clock(scan_path=path)
    run(clock.pass_once())
    ids = lambda: sorted(e["issue"] for e in json.loads(path.read_text())["issues"])  # noqa: E731
    assert ids() == ["held-1", "o-1", "o-2"]
    fb.boards["b"]["issues"]["o-1"]["status"] = "closed"
    del fb.boards["b"]["issues"]["o-2"]
    run(clock.pass_once())
    assert ids() == ["held-1"]


def test_the_file_is_written_only_when_its_content_changed(tmp_path):
    path = tmp_path / "scan.json"
    fb = FakeBoards({"b": board()})
    clock = fb.clock(scan_path=path)
    run(clock.pass_once())
    first = path.stat().st_mtime_ns
    run(clock.pass_once())
    assert path.stat().st_mtime_ns == first
    assert not list(tmp_path.glob("scan.json.*"))      # no scratch file is left behind


def test_an_unmerged_note_is_not_written_again_after_a_restart_from_the_file(tmp_path):
    path = tmp_path / "scan.json"
    fb = FakeBoards({"b": board("closed", "duplicate of pre-9")})
    seen = hc.MemoryNotified()
    run(fb.clock(scan_path=path, notified=seen).pass_once())
    run(fb.clock(scan_path=path, notified=seen).pass_once())
    again = fb.clock(scan_path=path, notified=seen)
    fb.reads = 0
    for _ in range(3):
        run(again.pass_once())
    assert len(fb.writes) == 1 and fb.reads == 0


def test_an_issue_with_an_unannounced_mark_is_read_again_after_a_restart(tmp_path):
    path = tmp_path / "scan.json"
    fb = FakeBoards({"b": board("closed", "merged abc1234")})
    fb.notify = lambda *a: False                   # nobody could be told
    first = fb.clock(scan_path=path)
    run(first.pass_once())
    run(first.pass_once())
    fb.notices.clear()
    fb.notify = lambda board_, issue, hold, kind, text: fb.notices.append((issue["id"], kind))
    run(fb.clock(scan_path=path).pass_once())
    assert fb.notices == [("held-1", "released")]
