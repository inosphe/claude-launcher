"""``claunch sessions NAME`` asks for one name, off the daemon's filter.

Agents asked "which sessions are s7458-l and its children" and, finding no
positional, piped the whole roster through grep -- 7.7 s and 45 MB of output
to keep ten rows (measured 2026-11-30). The daemon has answered a name filter
all along (``?q=``); what was missing was a form anyone reaches for.

Two things are pinned here: the bare NAME reaches the daemon as ``q=``, and a
search that finds nothing says so -- and names the widening flag when the
project narrowing, not the name, is why it found nothing.
"""

from __future__ import annotations

import argparse

import pytest

from claude_launcher import projects
from claude_launcher import cli_sessions


class _Client:
    """Answers the list endpoints and records the paths asked for.

    ``elsewhere`` is the total the count-only read (``limit=0``, no project
    filter) answers -- the matches a session's project narrowing left out.
    """

    def __init__(self, rows, total=None, counts=None, elsewhere=None):
        self.rows = rows
        self.total = len(rows) if total is None else total
        self.counts = counts or {"running": len(rows)}
        self.elsewhere = self.total if elsewhere is None else elsewhere
        self.paths = []

    def get(self, path, **kwargs):
        self.paths.append(path)
        if "limit=0" in path:
            return {"total": self.elsewhere}
        return {"sessions": self.rows, "total": self.total, "counts": self.counts}


def _args(**kw):
    base = dict(project=None, all=False, archived=False, state=None, limit=None,
                cursor=None, mesh=None, parent=None, search=None, name=None)
    base.update(kw)
    return argparse.Namespace(**base)


@pytest.fixture()
def run(monkeypatch):
    """Run ``_cmd_sessions`` against a fake client and report what happened."""

    def go(rows, args, *, own="claunch", scope_project="claunch", elsewhere=None,
           capsys=None):
        client = _Client(rows, elsewhere=elsewhere)
        monkeypatch.setattr(cli_sessions.daemon_client, "connect_with_diagnosis",
                            lambda: (client, None))
        monkeypatch.setattr(cli_sessions.projects, "listing_scope",
                            lambda asked, **kw: projects.ListingScope(scope_project, own=bool(own)))
        monkeypatch.setattr(cli_sessions, "sessions_default_limit", lambda cfg=None: 50)
        monkeypatch.setattr(cli_sessions, "_print_relay_status", lambda c: None)
        code = cli_sessions._cmd_sessions(args)
        out, err = capsys.readouterr()
        return code, out, err, client

    return go


ROW = {"name": "s7458-l", "status": "running", "harness": "claude",
       "profile": "nc:claude", "project": "claunch", "cols": 345, "rows": 57,
       "cwd": "/w/s7458-l"}


def test_a_bare_name_reaches_the_daemon_as_the_name_filter(run, capsys):
    code, out, err, client = run([ROW], _args(name="s7458-l"), capsys=capsys)
    assert code == 0
    assert "s7458-l" in out
    assert any("q=s7458-l" in p for p in client.paths), client.paths


def test_the_flag_wins_when_both_are_given(run, capsys):
    """An explicit --search is what the caller spelled out; the bare name is
    the shorthand, so a disagreement resolves to the flag."""
    code, out, err, client = run([ROW], _args(name="ignored", search="s7458-l"),
                                 capsys=capsys)
    assert code == 0
    asked = [p for p in client.paths if "sessions?" in p]
    assert asked and all("q=s7458-l" in p for p in asked), asked
    assert not any("q=ignored" in p for p in client.paths)


def test_a_name_that_matches_nothing_says_so_and_names_the_widening_flag(run, capsys):
    """The usual failure: the name exists, in another project. Saying only
    'no sessions in project' leaves the caller reading 'it is gone'."""
    code, out, err, client = run([], _args(name="other-l"), capsys=capsys)
    assert code == 0
    assert "no session name contains 'other-l'" in out
    assert "claunch sessions other-l --project all" in out


def test_a_match_in_another_project_is_counted_under_the_same_name(run, capsys):
    """The footer's hidden count is read against the same name filter, so the
    command it prints keeps the name instead of making the caller filter
    again."""
    code, out, err, client = run([], _args(name="other-l"), elsewhere=2, capsys=capsys)
    assert code == 0
    assert "2 session(s) in other projects not shown" in out
    assert "claunch sessions other-l --project all" in out


def test_without_a_search_nothing_is_said_about_names(run, capsys):
    """A plain listing keeps its old sentence; the name note belongs to a
    search only."""
    code, out, err, client = run([], _args(), capsys=capsys)
    assert code == 0
    assert "no sessions in project 'claunch'" in out
    assert "no session name contains" not in out


def test_a_wide_scope_does_not_print_the_widening_hint(run, capsys):
    """Outside a managed session (or with --project all) nothing narrowed the
    read, so there is no other project to point at."""
    code, out, err, client = run([], _args(name="ghost"), own=None,
                                 scope_project="", capsys=capsys)
    assert code == 0
    assert "no session name contains 'ghost'" in out
    assert "--project all" not in out
