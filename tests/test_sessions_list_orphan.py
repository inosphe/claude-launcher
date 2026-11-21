"""`claunch sessions` tells an orphan from a root (claunch-ikiys), and pages
the list (claunch-pxir7.2).

A session whose parent was removed with nothing above it to take it used to
list exactly like a session a human started. It is drawn at the top level
still -- its parent is gone -- but the row says whose child it was. Whether
a parent is gone is the daemon's mark (``parent_not_listed``/``parent_state``,
``parent_off_page``) made against the read's whole scope; the CLI only words
it, so a page never judges a parent by the fifty rows it holds.
"""
from urllib.parse import parse_qs, urlsplit

from claude_launcher import cli, daemon_client


def _row(name, **extra):
    row = {
        "name": name, "status": "idle", "exit_code": None, "harness": "claude",
        "profile": "p", "cols": 100, "rows": 30, "cwd": "/w", "parent": None,
    }
    row.update(extra)
    return row


class _Client:
    """A daemon that answers fixed rows and records what it was asked."""

    def __init__(self, rows, **doc):
        self.rows = rows
        self.doc = doc
        self.asked = []

    def get(self, path, **_kw):
        if path.startswith("/api/sessions"):
            q = {k: v[0] for k, v in parse_qs(urlsplit(path).query).items()}
            self.asked.append(q)
            want = q.get("project", "")
            rows = [r for r in self.rows if not want or r.get("project") == want]
            if q.get("limit") == "0":
                return {"sessions": [], "total": len(rows), "next_cursor": None}
            return {"sessions": rows, **self.doc}
        if path == "/api/daemon":
            return {"relay": None}
        raise AssertionError(path)


def _run(monkeypatch, capsys, client, *argv):
    monkeypatch.setattr(
        daemon_client, "connect_with_diagnosis", lambda *a, **k: (client, None)
    )
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    assert cli.main(["sessions", *argv]) == 0
    return capsys.readouterr().out


def _lines(monkeypatch, capsys, rows, project="all", **doc):
    out = _run(monkeypatch, capsys, _Client(rows, **doc), "--project", project)
    return {
        line.split()[0]: line for line in out.splitlines()
        if line.strip() and not line.startswith(" ")
    }


def test_an_orphan_row_names_the_parent_it_lost(monkeypatch, capsys):
    lines = _lines(monkeypatch, capsys, [
        _row("root1"), _row("kid", orphan_of="gone"),
    ])
    assert lines["kid"].endswith("(orphan of gone)")
    assert "orphan" not in lines["root1"]


def test_the_daemon_marks_word_each_parent_state(monkeypatch, capsys):
    lines = _lines(monkeypatch, capsys, [
        _row("k1", parent="ghost", parent_not_listed="ghost", parent_state="removed"),
        _row("k2", parent="old", parent_not_listed="old", parent_state="archived"),
        _row("k3", parent="far", parent_not_listed="far", parent_state="other-project"),
        _row("k4", parent="lead", parent_not_listed="lead", parent_state="filtered"),
        _row("k5", parent="up", parent_off_page=True),
    ])
    assert lines["k1"].endswith("(orphan of ghost)")
    assert lines["k2"].endswith("(orphan of old: archived)")
    assert lines["k3"].endswith("(orphan of far: other-project)")
    assert lines["k4"].endswith("(parent lead filtered out)")
    assert lines["k5"].endswith("(parent up not in this listing)")


def test_a_parent_the_daemon_did_not_mark_is_not_guessed_at(monkeypatch, capsys):
    """The page no longer infers: a parent missing from these rows may be on
    the next page, and only the daemon sees the whole scope."""
    lines = _lines(monkeypatch, capsys, [_row("kid", parent="ghost")])
    assert "orphan" not in lines["kid"] and "parent" not in lines["kid"]


def test_a_child_under_its_parent_is_not_marked(monkeypatch, capsys):
    out = _lines(monkeypatch, capsys, [_row("lead"), _row("w1", parent="lead")])
    assert "orphan" not in "".join(out.values())


def test_the_default_read_is_one_page_of_current_sessions(monkeypatch, capsys):
    client = _Client([_row("a")])
    _run(monkeypatch, capsys, client, "--project", "all")
    assert client.asked == [{"state": "current", "limit": "50"}]


def test_all_reads_every_state_without_a_limit(monkeypatch, capsys):
    client = _Client([_row("a")])
    _run(monkeypatch, capsys, client, "--project", "all", "--all")
    assert client.asked == [{"state": "all"}]


def test_the_footer_counts_the_scope_and_names_the_next_page(monkeypatch, capsys):
    rows = [_row(f"s{i}") for i in range(2)]
    client = _Client(rows, total=7, next_cursor="CUR",
                     counts={"running": 4, "hold": 1, "killed": 2, "archived": 3,
                             "current": 7})
    out = _run(monkeypatch, capsys, client, "--project", "all", "--limit", "2")
    assert "1 held/delayed session(s) are asleep" in out
    assert "2 exited session(s) kept for respawn" in out
    assert "3 archived session(s) not shown: 'claunch sessions --archived' lists them" in out
    assert ("showing 2 of 7 (most recently active first); next page: "
            "claunch sessions --project all --limit 2 --cursor CUR") in out


def test_a_session_scoped_listing_counts_the_rest_with_one_count_read(
        monkeypatch, capsys):
    """Inside a managed session the list narrows to its own project; how many
    rows that hid comes from a ``limit=0`` read, not the whole roster."""
    from claude_launcher import projects

    client = _Client([_row("lead", project="A"),
                      _row("w1", parent="lead", project="B",
                           parent_not_listed="lead", parent_state="other-project"),
                      _row("w2", parent="ghost", project="B",
                           parent_not_listed="ghost", parent_state="removed")])
    monkeypatch.setattr(
        daemon_client, "connect_with_diagnosis", lambda *a, **k: (client, None)
    )
    monkeypatch.setenv("CLAUNCH_SESSION", "w1")
    monkeypatch.setenv(projects.SESSION_ENV, "B")
    assert cli.main(["sessions"]) == 0
    out = capsys.readouterr().out
    rows = {line.split()[0]: line for line in out.splitlines() if line.startswith("w")}
    assert rows["w1"].endswith("(orphan of lead: other-project)")
    assert rows["w2"].endswith("(orphan of ghost)")
    assert client.asked[-1] == {"state": "current", "limit": "0"}
    assert "1 session(s) in other projects not shown" in out
