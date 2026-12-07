"""Session PR attribution, persistence, and poll cache invalidation."""
import pytest

from claude_launcher.cflow2 import frontend
from claude_launcher.cflow2.store import RunStore
from claude_launcher.daemon import session_prs

URL = "https://ghe.example.com/o/r/pull/7"


def test_wizard_records_survive_cache_reset_and_failed_push(home, tmp_path):
    result = {"ok": True, "pr": {"url": URL, "isDraft": True},
              "branch": "s1-feature", "base": "master"}
    session_prs.record("s1", result, {"title": "Show PRs"})
    session_prs.record("s1", {"ok": False}, {})
    session_prs._cache.clear()
    rows = session_prs.for_session(str(tmp_path), "s1")
    assert len(rows) == 1
    assert rows[0]["title"] == "Show PRs"
    assert rows[0]["draft"] is True
    assert session_prs.for_session(str(tmp_path), "s2") == []


def test_workflow_collection_overrides_landing_and_invalidates_cache(home, tmp_path):
    st = RunStore(str(tmp_path), "s1")
    st.write_chart(frontend.compile_text("""cflow: 2
name: test-prs
nodes:
  wait: {prompt: wait}
body: wait
"""))
    state = {"data": {"landing": {"pr_url": URL, "base": "master"}},
             "collections": {"prs": {"items": [
                 {"url": URL, "number": 7, "branch": "s1-feature", "status": "open"},
                 {"url": "https://other.example.com/o/r/pull/7", "status": "closed"},
             ]}}}
    st.save_state(state)
    rows = session_prs.for_session(str(tmp_path), "s1")
    assert len(rows) == 2  # same number on another host is a different PR
    assert rows[1]["base"] == "master"
    assert rows[1]["status"] == "open"
    rows[1]["status"] = "corrupted by caller"
    assert session_prs.for_session(str(tmp_path), "s1")[1]["status"] == "open"
    state["collections"]["prs"]["items"][0]["status"] = "merged"
    st.save_state(state)
    # The checkpoint must win even if the JSON projection is stale.
    st.state_path.write_text("{}", encoding="utf-8")
    assert session_prs.for_session(str(tmp_path), "s1")[1]["status"] == "merged"
    assert session_prs.for_session(str(tmp_path), "s2") == []


def test_missing_and_corrupt_state_do_not_break_session_poll(home, tmp_path):
    assert session_prs.for_session(str(tmp_path), "s1") == []
    st = RunStore(str(tmp_path), "s1")
    st.dir.mkdir(parents=True)
    st.state_path.write_text("broken", encoding="utf-8")
    assert session_prs.for_session(str(tmp_path), "s1") == []


@pytest.mark.parametrize("url", ["javascript:alert(1)", "file:///o/r/pull/7",
    "https://ghe.example.com/o/r/issues/7", "https://u:p@ghe.example.com/o/r/pull/7"])
def test_only_safe_pr_urls_are_published(url):
    assert session_prs.clean({"url": url}) is None


def test_collection_stamp_is_kept_and_rows_come_newest_first(home, tmp_path):
    """The PR page files rows under the ``at`` the collection stamped
    (claunch-ijkge). Reading the stamp has to survive ``clean`` -- until it
    did, every row reached the page without a date and the timeline could
    only show one undated bucket."""
    st = RunStore(str(tmp_path), "s1")
    st.write_chart(frontend.compile_text("""cflow: 2
name: test-prs
nodes:
  wait: {prompt: wait}
body: wait
"""))
    st.save_state({"data": {}, "collections": {"prs": {"items": [
        {"url": "https://ghe.example.com/o/r/pull/1", "number": 1,
         "at": "2026-11-01T10:00:00+00:00", "seq": 4},
        {"url": "https://ghe.example.com/o/r/pull/2", "number": 2,
         "at": "2026-11-02T10:00:00+00:00", "seq": 5},
        # written before the stamp existed: it keeps the old order, after the
        # dated rows, and the page says the date is unknown rather than
        # inventing one
        {"url": "https://ghe.example.com/o/r/pull/3", "number": 3},
    ]}}})
    rows = session_prs.for_session(str(tmp_path), "s1")
    assert [r["number"] for r in rows] == [2, 1, 3]
    assert rows[0]["at"] == "2026-11-02T10:00:00+00:00"
    assert rows[0]["seq"] == 5
    assert "at" not in rows[2]


def test_collection_epoch_stamp_becomes_an_iso_string(home, tmp_path):
    """A v2 collection stamps ``at`` as epoch seconds, an ``int``/``float``.
    ``clean`` used to keep only strings, so rows written by a run's own
    collection reached the PR page undated and the date timeline collapsed to
    one ``날짜 미상`` bucket (claunch-ijkge.4.1). The number is normalised to the
    same ISO-8601 UTC form ``utcnow()`` writes, so collection rows and wizard
    rows sort and group together."""
    st = RunStore(str(tmp_path), "s1")
    st.write_chart(frontend.compile_text("""cflow: 2
name: test-prs
nodes:
  wait: {prompt: wait}
body: wait
"""))
    st.save_state({"data": {}, "collections": {"prs": {"items": [
        {"url": "https://ghe.example.com/o/r/pull/1", "number": 1,
         "at": 1793624990.9443326, "seq": 4},
        {"url": "https://ghe.example.com/o/r/pull/2", "number": 2,
         "at": 1793847699.7279878, "seq": 5},
        {"url": "https://ghe.example.com/o/r/pull/3", "number": 3,
         "at": "2026-11-03T12:46:40+00:00", "seq": 6},
    ]}}})
    rows = session_prs.for_session(str(tmp_path), "s1")
    assert [r["number"] for r in rows] == [2, 3, 1]
    assert [r["at"] for r in rows] == ["2026-11-05T03:01:39+00:00",
                                       "2026-11-03T12:46:40+00:00",
                                       "2026-11-02T13:09:50+00:00"]


def test_unusable_stamps_are_dropped_instead_of_breaking_the_poll():
    assert "at" not in session_prs.clean({"url": URL, "at": True})
    assert "at" not in session_prs.clean({"url": URL, "at": float("nan")})
    assert "at" not in session_prs.clean({"url": URL, "at": float("inf")})


def test_wizard_records_carry_a_stamp(home, tmp_path):
    session_prs.record("s1", {"ok": True, "pr": {"url": URL}, "branch": "b", "base": "master"},
                       {"title": "t"})
    [row] = session_prs.for_session(str(tmp_path), "s1")
    assert isinstance(row.get("at"), str) and row["at"]


def _seed_wizard_row(tmp_path):
    session_prs.record("s1", {"ok": True, "pr": {"url": URL}, "branch": "b", "base": "master"},
                       {"title": "t"})
    return session_prs.paths.session_dir("s1") / "prs.json"


def _stat_spy(monkeypatch):
    from pathlib import Path
    calls = []
    real = Path.stat

    def spy(self, *a, **kw):
        calls.append(str(self))
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "stat", spy)
    return calls


def test_ttl_serves_the_cached_copy_without_a_stat(home, tmp_path, monkeypatch):
    _seed_wizard_row(tmp_path)
    first = session_prs.for_session(str(tmp_path), "s1")
    calls = _stat_spy(monkeypatch)
    rows = session_prs.for_session(str(tmp_path), "s1", ttl=60.0)
    # Only the shared title cache is looked at (once per row, by pr_stamps);
    # none of this session's own record files is.
    shared = str(session_prs.pr_stamps.path())
    assert [c for c in calls if c != shared] == [] and rows == first
    rows[0]["title"] = "corrupted by caller"
    assert session_prs.for_session(str(tmp_path), "s1", ttl=60.0) == first


def test_after_the_ttl_a_changed_file_is_seen(home, tmp_path, monkeypatch):
    path = _seed_wizard_row(tmp_path)
    session_prs.for_session(str(tmp_path), "s1", ttl=60.0)
    import json
    path.write_text(json.dumps([{"url": URL, "title": "changed"}]), encoding="utf-8")
    assert session_prs.for_session(str(tmp_path), "s1", ttl=60.0)[0]["title"] == "t"
    clock = session_prs.time.monotonic() + 61
    monkeypatch.setattr(session_prs.time, "monotonic", lambda: clock)
    assert session_prs.for_session(str(tmp_path), "s1", ttl=60.0)[0]["title"] == "changed"


def test_ttl_zero_verifies_every_call_and_an_empty_cache_reads(home, tmp_path, monkeypatch):
    path = _seed_wizard_row(tmp_path)
    session_prs._cache.clear()
    assert session_prs.for_session(str(tmp_path), "s1", ttl=60.0)[0]["title"] == "t"
    import json
    path.write_text(json.dumps([{"url": URL, "title": "changed"}]), encoding="utf-8")
    calls = _stat_spy(monkeypatch)
    assert session_prs.for_session(str(tmp_path), "s1")[0]["title"] == "changed"
    assert calls


def test_recording_a_pr_drops_the_kept_copy(home, tmp_path):
    _seed_wizard_row(tmp_path)
    session_prs.for_session(str(tmp_path), "s1", ttl=60.0)
    session_prs.record("s1", {"ok": True, "pr": {"url": URL + "8"}, "branch": "b", "base": "m"},
                       {"title": "t2"})
    assert len(session_prs.for_session(str(tmp_path), "s1", ttl=60.0)) == 2


def _sessions(tmp_path, count):
    """``count`` sessions, each with one recorded PR in its ``prs.json``."""
    import json
    names = []
    for i in range(count):
        name = f"s{i}"
        path = session_prs.paths.session_dir(name) / "prs.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps([{"url": f"{URL[:-1]}{i + 1}"}]), encoding="utf-8")
        names.append(name)
    return names


def _load_spy(monkeypatch):
    """The sessions whose record was read (a cache miss reads ``prs.json``)."""
    reads = []
    real = session_prs._read

    def spy(path):
        reads.append(path.parent.name)
        return real(path)

    monkeypatch.setattr(session_prs, "_read", spy)
    return reads


def test_a_full_pass_over_more_sessions_than_the_old_bound_reads_each_record_once(
        home, tmp_path, monkeypatch):
    """A state=all list reads every session in the registry in a row
    (11,719 on 2026-12-07). The cache used to clear itself at 1,024 entries,
    so the second pass read almost every record again (claunch-xc4af)."""
    names = _sessions(tmp_path, 1100)
    first = {n: session_prs.for_session(str(tmp_path), n) for n in names}
    reads = _load_spy(monkeypatch)
    for ttl in (60.0, 0.0):
        again = {n: session_prs.for_session(str(tmp_path), n, ttl=ttl) for n in names}
        assert again == first
    assert reads == []


def test_a_full_cache_drops_the_least_recently_read_session_only(
        home, tmp_path, monkeypatch):
    monkeypatch.setattr(session_prs, "CACHE_MAX", 2)
    a, b, c = _sessions(tmp_path, 3)
    session_prs.for_session(str(tmp_path), a)
    session_prs.for_session(str(tmp_path), b)
    session_prs.for_session(str(tmp_path), a)  # b is now the oldest read
    session_prs.for_session(str(tmp_path), c)
    reads = _load_spy(monkeypatch)
    session_prs.for_session(str(tmp_path), a)
    session_prs.for_session(str(tmp_path), c)
    assert reads == []
    session_prs.for_session(str(tmp_path), b)
    assert reads == [b]


def test_a_title_cache_write_shows_up_without_re_reading_any_session(
        home, tmp_path, monkeypatch):
    """The title cache is shared by every session. Signing each session's
    cached answer with it made one background title write re-read every
    session's run state on the next list (claunch-xc4af)."""
    names = _sessions(tmp_path, 3)
    for n in names:
        assert "title" not in session_prs.for_session(str(tmp_path), n)[0]
    url = session_prs.for_session(str(tmp_path), names[1])[0]["url"]
    session_prs.pr_stamps.record(url, title="learned later")
    reads = _load_spy(monkeypatch)
    rows = {n: session_prs.for_session(str(tmp_path), n) for n in names}
    assert reads == []
    assert rows[names[1]][0]["title"] == "learned later"
    assert "title" not in rows[names[0]][0]
