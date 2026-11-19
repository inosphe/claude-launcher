"""The dashboard's notice store, shared by every browser (claunch-mfzlv).

A card read or put away in one browser goes down in the others on their next
poll. ``dismissed`` only goes one way; a ``read`` change made against an
older base than the stored read is refused and the stored record comes back
as a conflict. The records survive a daemon restart through their file.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import notice_sync, paths
from claude_launcher.daemon.notice_sync import NoticeSyncStore


def _store(tmp_path):
    return NoticeSyncStore(tmp_path / "notice-sync.json")


def _rec(rows, nid):
    return next(r for r in rows if r["id"] == nid)


def test_dismiss_reaches_another_browser(tmp_path):
    s = _store(tmp_path)
    first = s.sync({"epoch": "", "since": 0, "changes": []})
    out = s.sync({"epoch": first["epoch"], "since": 0,
                  "changes": [{"id": "qa:q1:open", "dismissed": True}]})
    other = s.sync({"epoch": first["epoch"], "since": first["seq"], "changes": []})
    rec = _rec(other["changes"], "qa:q1:open")
    assert rec["dismissed"] is True and rec["read"] is None
    assert out["seq"] == other["seq"] == 1


def test_dismissed_only_goes_one_way(tmp_path):
    s = _store(tmp_path)
    s.apply([notice_sync.clean_change({"id": "a", "dismissed": True})])
    applied, conflicts = s.apply([notice_sync.clean_change({"id": "a", "dismissed": False})])
    assert applied == [] and conflicts == []
    assert s.since(0)[0]["dismissed"] is True


def test_same_change_twice_moves_nothing(tmp_path):
    s = _store(tmp_path)
    s.apply([notice_sync.clean_change({"id": "a", "dismissed": True, "read": True})])
    seq = s.seq
    applied, conflicts = s.apply([notice_sync.clean_change({"id": "a", "dismissed": True, "read": True})])
    assert applied == [] and conflicts == [] and s.seq == seq


def test_read_against_older_base_is_a_conflict(tmp_path):
    s = _store(tmp_path)
    s.apply([notice_sync.clean_change({"id": "a", "read": True})])
    seen = s.seq
    # Browser A, knowing the read above, marks it unread.
    s.apply([notice_sync.clean_change({"id": "a", "read": False, "base": seen})])
    # Browser B still at the first state marks it read again: refused.
    applied, conflicts = s.apply([notice_sync.clean_change({"id": "a", "read": True, "base": seen})])
    assert applied == []
    assert conflicts[0]["id"] == "a" and conflicts[0]["read"] is False
    assert s.since(0)[0]["read"] is False


def test_read_with_current_base_passes(tmp_path):
    s = _store(tmp_path)
    s.apply([notice_sync.clean_change({"id": "a", "read": True})])
    applied, conflicts = s.apply([notice_sync.clean_change({"id": "a", "read": False, "base": s.seq})])
    assert conflicts == [] and applied[0]["read"] is False


def test_dismiss_after_read_is_seen_by_a_poll_at_that_seq(tmp_path):
    """A dismiss on a record whose read was the last write still moves seq:
    a browser polling from that seq must get it."""
    s = _store(tmp_path)
    s.apply([notice_sync.clean_change({"id": "a", "read": True})])
    seen = s.seq
    s.apply([notice_sync.clean_change({"id": "a", "dismissed": True})])
    assert [r["id"] for r in s.since(seen)] == ["a"]


def test_a_conflict_does_not_block_the_dismiss_in_the_same_change(tmp_path):
    s = _store(tmp_path)
    s.apply([notice_sync.clean_change({"id": "a", "read": False})])
    applied, conflicts = s.apply([notice_sync.clean_change({"id": "a", "read": True, "dismissed": True})])
    assert [r["id"] for r in applied] == ["a"] and [r["id"] for r in conflicts] == ["a"]
    rec = s.since(0)[0]
    assert rec["dismissed"] is True and rec["read"] is False


def test_records_survive_a_restart(tmp_path):
    s = _store(tmp_path)
    s.apply([notice_sync.clean_change({"id": "a", "read": True, "dismissed": True})])
    again = _store(tmp_path)
    assert again.epoch == s.epoch and again.seq == s.seq
    assert again.since(0)[0]["read"] is True


def test_another_epoch_reads_from_the_start(tmp_path):
    s = _store(tmp_path)
    s.apply([notice_sync.clean_change({"id": "a", "dismissed": True})])
    out = s.sync({"epoch": "another-file", "since": 99, "changes": []})
    assert [r["id"] for r in out["changes"]] == ["a"]


def test_oldest_records_are_trimmed(tmp_path, monkeypatch):
    monkeypatch.setattr(notice_sync, "MAX_RECORDS", 3)
    s = _store(tmp_path)
    for i in range(5):
        s.apply([notice_sync.clean_change({"id": f"n{i}", "dismissed": True})])
    assert [r["id"] for r in s.since(0)] == ["n2", "n3", "n4"]


@pytest.mark.parametrize("bad", [
    {"changes": "x"},
    {"changes": [{"id": ""}]},
    {"changes": [{"id": "a", "read": "yes"}]},
    {"changes": [{"id": "a", "base": -1}]},
    {"changes": [{"id": "x" * (notice_sync.MAX_ID + 1)}]},
    {"since": "1"},
])
def test_malformed_bodies_are_refused(tmp_path, bad):
    with pytest.raises(ValueError):
        _store(tmp_path).sync(bad)


def test_unreadable_file_starts_empty(tmp_path):
    (tmp_path / "notice-sync.json").write_text("{not json", encoding="utf-8")
    s = _store(tmp_path)
    assert s.since(0) == [] and s.epoch


def test_path_is_in_the_daemon_dir():
    assert paths.notice_sync_json().parent == paths.daemon_dir()


def test_route_answers_and_refuses(tmp_path):
    async def run():
        app = web.Application()
        notice_sync.install(app, _store(tmp_path))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post("/api/notices/sync", json={
                "epoch": "", "since": 0, "changes": [{"id": "thread:th-a:5", "dismissed": True}]})
            assert resp.status == 200
            doc = await resp.json()
            assert doc["seq"] == 1 and doc["changes"][0]["id"] == "thread:th-a:5"
            resp = await client.post("/api/notices/sync", json={"changes": [{"id": 3}]})
            assert resp.status == 400 and "id" in (await resp.json())["error"]
            resp = await client.post("/api/notices/sync", data="nope")
            assert resp.status == 400
        finally:
            await client.close()

    asyncio.run(run())
    saved = json.loads((tmp_path / "notice-sync.json").read_text(encoding="utf-8"))
    assert saved["records"]["thread:th-a:5"]["dismissed"] is True


# --- standing cards (claunch-q9hod) -----------------------------------------
# Which cards are up in some browser, so a page that opens puts back those and
# only those. Each ref is written by itself; no browser replaces the list.


def _refs(doc):
    return [r["ref"] for r in doc["standing"]]


def test_standing_up_is_answered_to_every_browser(tmp_path):
    s = _store(tmp_path)
    s.sync({"epoch": "", "since": 0, "standing": [{"ref": "gate:goto:7", "up": True}]})
    other = s.sync({"epoch": "", "since": 0})
    assert _refs(other) == ["gate:goto:7"]


def test_standing_from_two_browsers_is_a_union(tmp_path):
    """A phone and a desktop each send only their own up/down: neither list
    replaces the other."""
    s = _store(tmp_path)
    s.stand([{"ref": "a", "up": True}], now=100.0)
    s.stand([{"ref": "b", "up": True}], now=101.0)
    assert [r["ref"] for r in s.standing(now=102.0)] == ["a", "b"]
    s.stand([{"ref": "a", "up": False}], now=103.0)
    assert [r["ref"] for r in s.standing(now=104.0)] == ["b"]


def test_standing_down_of_an_unknown_ref_moves_nothing(tmp_path):
    s = _store(tmp_path)
    s.stand([{"ref": "nope", "up": False}], now=1.0)
    assert s.standing(now=2.0) == []
    assert not (tmp_path / "notice-sync.json").exists()


def test_standing_expires_after_the_ttl(tmp_path):
    s = _store(tmp_path)
    s.stand([{"ref": "old", "up": True}], now=1000.0)
    s.stand([{"ref": "new", "up": True}], now=1000.0 + notice_sync.STANDING_TTL)
    later = 1000.0 + notice_sync.STANDING_TTL + 1
    assert [r["ref"] for r in s.standing(now=later)] == ["new"]


def test_standing_up_again_renews_its_time(tmp_path):
    s = _store(tmp_path)
    s.stand([{"ref": "a", "up": True}], now=0.0)
    s.stand([{"ref": "a", "up": True}], now=notice_sync.STANDING_TTL)
    assert [r["ref"] for r in s.standing(now=notice_sync.STANDING_TTL + 10)] == ["a"]


def test_standing_keeps_the_newest_up_to_the_cap(tmp_path):
    s = _store(tmp_path)
    n = notice_sync.STANDING_MAX + 5
    for i in range(n):
        s.stand([{"ref": f"r{i}", "up": True}], now=float(i))
    refs = [r["ref"] for r in s.standing(now=float(n))]
    assert len(refs) == notice_sync.STANDING_MAX
    assert refs[0] == "r5" and refs[-1] == f"r{n - 1}"


def test_standing_survives_a_restart(tmp_path):
    s = _store(tmp_path)
    s.sync({"epoch": "", "since": 0, "standing": [{"ref": "qa:q1:open", "up": True}]})
    again = _store(tmp_path)
    assert _refs(again.sync({"epoch": "", "since": 0})) == ["qa:q1:open"]


def test_a_file_from_before_standing_still_loads(tmp_path):
    path = tmp_path / "notice-sync.json"
    path.write_text(json.dumps({"epoch": "e1", "seq": 3, "records": {
        "a": {"read": True, "read_seq": 3, "dismissed": False, "seq": 3, "at": ""}}}))
    s = NoticeSyncStore(path)
    doc = s.sync({"epoch": "e1", "since": 0})
    assert doc["standing"] == [] and _rec(doc["changes"], "a")["read"] is True


@pytest.mark.parametrize("bad", [
    "x", [1], [{"ref": "", "up": True}], [{"ref": "a"}], [{"ref": "a", "up": 1}],
    [{"ref": "a" * (notice_sync.MAX_ID + 1), "up": True}],
])
def test_malformed_standing_is_refused(tmp_path, bad):
    s = _store(tmp_path)
    with pytest.raises(ValueError):
        s.sync({"epoch": "", "since": 0, "standing": bad})


# --- deleted: a gate card taken out of every browser (claunch-nc3lk) --------


def test_delete_reaches_another_browser(tmp_path):
    s = _store(tmp_path)
    first = s.sync({"epoch": "", "since": 0, "changes": []})
    s.sync({"epoch": first["epoch"], "since": 0,
            "changes": [{"id": "gate:ask:ask2-1", "deleted": True}]})
    other = s.sync({"epoch": first["epoch"], "since": first["seq"], "changes": []})
    rec = _rec(other["changes"], "gate:ask:ask2-1")
    assert rec["deleted"] is True and rec["dismissed"] is False


def test_deleted_only_goes_one_way(tmp_path):
    """The daemon will not take a delete back: no browser can write the
    one-way field off, so a restore is that browser's own override."""
    s = _store(tmp_path)
    s.apply([notice_sync.clean_change({"id": "gate:ask:a", "deleted": True})])
    applied, conflicts = s.apply([notice_sync.clean_change({"id": "gate:ask:a", "deleted": False})])
    assert applied == [] and conflicts == []
    assert s.since(0)[0]["deleted"] is True


def test_a_delete_and_a_dismiss_are_separate_flags(tmp_path):
    s = _store(tmp_path)
    s.apply([notice_sync.clean_change({"id": "gate:ask:a", "dismissed": True})])
    s.apply([notice_sync.clean_change({"id": "gate:ask:a", "deleted": True})])
    rec = s.since(0)[0]
    assert rec["dismissed"] is True and rec["deleted"] is True


def test_the_same_delete_twice_moves_nothing(tmp_path):
    s = _store(tmp_path)
    s.apply([notice_sync.clean_change({"id": "gate:ask:a", "deleted": True})])
    seq = s.seq
    applied, conflicts = s.apply([notice_sync.clean_change({"id": "gate:ask:a", "deleted": True})])
    assert applied == [] and conflicts == [] and s.seq == seq


def test_delete_survives_a_restart(tmp_path):
    s = _store(tmp_path)
    s.sync({"epoch": "", "since": 0, "changes": [{"id": "gate:ask:a", "deleted": True}]})
    again = _store(tmp_path)
    assert _rec(again.sync({"epoch": "", "since": 0})["changes"], "gate:ask:a")["deleted"] is True


def test_the_route_carries_a_delete(tmp_path):
    """The page sends the delete over `POST /api/notices/sync`; a browser
    that pressed nothing reads it back from the same route."""
    async def run():
        app = web.Application()
        notice_sync.install(app, _store(tmp_path))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post("/api/notices/sync", json={
                "epoch": "", "since": 0,
                "changes": [{"id": "gate:ask:ask2-9", "deleted": True}]})
            assert resp.status == 200
            first = await resp.json()
            assert first["changes"][0]["deleted"] is True
            resp = await client.post("/api/notices/sync", json={
                "epoch": first["epoch"], "since": 0, "changes": []})
            doc = await resp.json()
            rec = _rec(doc["changes"], "gate:ask:ask2-9")
            assert rec["deleted"] is True and rec["dismissed"] is False
        finally:
            await client.close()

    asyncio.run(run())


def test_a_file_from_before_deleted_still_loads(tmp_path):
    """A record written before the field existed has none; it reads as not
    deleted rather than as malformed."""
    path = tmp_path / "notice-sync.json"
    path.write_text(json.dumps({"epoch": "e1", "seq": 3, "records": {
        "a": {"read": None, "read_seq": 0, "dismissed": True, "seq": 3, "at": ""}}}))
    s = NoticeSyncStore(path)
    rec = _rec(s.sync({"epoch": "e1", "since": 0})["changes"], "a")
    assert rec["deleted"] is False and rec["dismissed"] is True


@pytest.mark.parametrize("bad", [{"id": "a", "deleted": "yes"}, {"id": "a", "deleted": 1}])
def test_a_non_bool_deleted_is_ignored_not_stored(tmp_path, bad):
    """clean_change only takes an explicit true; anything else is not a
    delete, which is how `dismissed` has always been read."""
    ch = notice_sync.clean_change(bad)
    assert "deleted" not in ch
