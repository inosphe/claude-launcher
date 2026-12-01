"""Roster clients read a ``fields=`` preset and judge as they did on full rows
(claunch-pxir7.4).

Each client is run twice over one fixture: once answered with full session
rows (extra keys included, as ``GET /api/sessions`` answers them), once with
the same rows cut to the preset it now asks for. The answers must be equal --
a key the client reads that the preset leaves out shows up here as a
different answer. tests/test_sessions_list_presets.py pins the other half:
the route's preset row is the full row cut to those keys.

No client filters the roster with ``?cwd=``: it is a display filter that can
miss a session only a branch inference places (docs/session-listing.md). Each
client names its own ``state`` -- the list's default is ``current`` now
(claunch-0ephi.9), and ``tests/test_session_list_state_calls.py`` holds that
no in-tree caller leaves it out. The two occupancy clients ask for
``current`` (an archived record can carry neither a place nor a process); the
worktree, timeline and picker clients ask for ``all`` (each of them documents
that it reads archived records too).
"""

from __future__ import annotations

import asyncio
import os

import pytest

from claude_launcher import cli_worktree, daemon_client, wizard, workspace_check
from claude_launcher.cflow import checkout
from claude_launcher.daemon.session_listing import FIELD_PRESETS, task_line
from claude_launcher.timeline import collect
from claude_launcher.timeline.ledger import Ledger
from test_daemon_wedge import _stub_connect

#: What a full row carries beside the keys any client reads.
NOISE = {"task": "x" * 50, "context": {"pct": 12}, "token_usage": {"in": 1},
         "prs": [], "viewers": 0, "pid": 4242, "model": "m", "effort": "high"}


def _cut(rows, preset):
    """What the route answers for ``rows`` under ``preset``: the keys cut,
    and ``task_line`` (the one key that is a cut of a value) computed."""
    keys = FIELD_PRESETS[preset]
    out = []
    for r in rows:
        row = {k: r.get(k) for k in keys}
        if "task_line" in row:
            row["task_line"] = task_line(r.get("task"))
        out.append(row)
    return out


def _full(*rows):
    return [{**NOISE, **r} for r in rows]


# --------------------------------------------------------------------------- #
# cflow/checkout.py: inspect and occupant
# --------------------------------------------------------------------------- #
def _checkout_answers(monkeypatch, rows, *, cwd, session):
    asked = []

    class Client:
        def get(self, path, **kw):
            asked.append(path)
            return {"sessions": rows}

    _stub_connect(monkeypatch, daemon_client, Client)
    return checkout.inspect(session=session, cwd=cwd), checkout.occupant(cwd), asked


@pytest.fixture
def places(tmp_path):
    main = tmp_path / "main"
    wt = tmp_path / "wt"
    other = tmp_path / "other"
    for d in (main, wt, other):
        d.mkdir()
    return main, wt, other


def _occupancy_fixture(main, wt, other):
    return _full(
        {"name": "me", "cwd": str(main), "work_cwd": str(wt), "status": "busy"},
        # moved into my worktree: a neighbour by record (and by work_cwd)
        {"name": "mover", "cwd": str(main), "work_cwd": str(wt), "status": "idle",
         "parent": "me", "location": {"path": str(wt), "source": "migrate"}},
        # started here, moved away: not a neighbour
        {"name": "leaver", "cwd": str(wt), "work_cwd": str(other), "status": "idle",
         "location": {"path": str(other), "source": "migrate"}},
        # stands here but exited: nobody
        {"name": "ghost", "cwd": str(wt), "status": "exited", "exited_at": "2026-11-01",
         "location": {"path": str(wt), "source": "created"}},
        {"name": "far", "cwd": str(other), "status": "busy"},
    )


def test_checkout_judges_the_preset_rows_as_it_judged_full_rows(monkeypatch, places):
    main, wt, other = places
    rows = _occupancy_fixture(main, wt, other)
    on_full = _checkout_answers(monkeypatch, rows, cwd=str(wt), session="me")
    on_cut = _checkout_answers(monkeypatch, _cut(rows, "occupancy"), cwd=str(wt), session="me")
    assert on_full[:2] == on_cut[:2]
    occ, who, asked = on_cut
    # constants of the fixture
    assert occ.peers == ("mover",)
    assert occ.session_cwd == os.path.realpath(wt)
    assert who == ""  # two live sessions stand there: ambiguous
    assert asked == [checkout.ROSTER_PATH, checkout.ROSTER_PATH]
    assert checkout.ROSTER_PATH == "/api/sessions?fields=occupancy&state=current"


def test_checkout_asks_for_the_roster_with_its_state_named(monkeypatch, places):
    """``?cwd=`` stays off -- it can miss a session only a branch inference
    places. ``state`` is named, and it is ``current``: an archived record
    carries neither ``work_cwd`` nor a live process, so it can never be an
    occupant, while an exited record that is not archived still carries its
    place and stays in. ``?state=active`` would have dropped that one, which
    is why the narrowest state is not the answer here (claunch-0ephi.9)."""
    assert "cwd=" not in checkout.ROSTER_PATH and "state=current" in checkout.ROSTER_PATH
    assert "cwd=" not in workspace_check.ROSTER_PATH
    assert "state=current" in workspace_check.ROSTER_PATH


# --------------------------------------------------------------------------- #
# workspace_check.py: the occupancy axis
# --------------------------------------------------------------------------- #
def _axis(monkeypatch, rows, here, *, strict=False, trees=None, accesses=None):
    asked = []

    class Client:
        def get(self, path):
            asked.append(path)
            if path == workspace_check.ROSTER_PATH:
                return {"sessions": rows}
            if path == workspace_check.TREES_PATH:
                return trees if trees is not None else {"trees": []}
            if path.endswith("/access"):
                name = path.rsplit("/", 2)[-2]
                answer = (accesses or {}).get(name)
                return answer if answer is not None else {"access": "ro",
                                                          "reason": "no location record"}
            raise daemon_client.DaemonClientError(f"no route {path}")

    monkeypatch.setattr(workspace_check, "is_linked_worktree", lambda path: True)
    axis = workspace_check.occupancy_axis(Client(), "me", str(here), strict_unknown=strict)
    return (axis.ok, axis.detail), asked


@pytest.mark.parametrize("strict", [False, True])
def test_the_occupancy_axis_reads_the_same_on_the_preset(monkeypatch, places, strict):
    """The preset now carries the location record and ``quick_fork_of``, which
    is what the axis judges standing by (claunch-fnu6g F). ``work_cwd`` alone
    no longer places anybody, so the cut row and the full row agree.

    The ``broken`` row is the strict pin's other branch: no location record
    and a broken ``work_cwd`` means the axis cannot place that session, and
    ``cli_workspace`` refuses on that answer (review of 880e8192a)."""
    main, wt, other = places
    rows = _occupancy_fixture(main, wt, other) + _full(
        {"name": "broken", "cwd": str(other), "status": "idle", "work_cwd_error": "gone"})
    trees = {"trees": [{"path": str(wt), "owner": "me", "co_writers": []}]}
    accesses = {"mover": {"access": "rw", "reason": "location record (migrate)"}}
    on_full, _ = _axis(monkeypatch, rows, wt, strict=strict, trees=trees, accesses=accesses)
    on_cut, asked = _axis(monkeypatch, _cut(rows, "occupancy"), wt, strict=strict,
                          trees=trees, accesses=accesses)
    assert on_full == on_cut
    assert asked[0] == workspace_check.ROSTER_PATH
    if strict:
        assert on_cut[0] is None and "broken" in on_cut[1]
    else:
        assert on_cut[0] is False and "mover" in on_cut[1]


# --------------------------------------------------------------------------- #
# cli_worktree.py
# --------------------------------------------------------------------------- #
def test_cli_worktree_reads_the_worktree_preset_and_files_the_same(places):
    main, wt, other = places
    rows = _full(
        {"name": "run", "cwd": str(wt), "status": "busy", "created_at": "t1"},
        {"name": "held", "cwd": str(wt), "status": "exited", "held_at": "t2"},
        {"name": "done", "cwd": str(other), "status": "exited", "exit_code": 0},
        {"name": "old", "cwd": str(main), "status": "exited", "archived_at": "t3"},
    )

    def read(answer):
        asked = []

        class Client:
            def get(self, path):
                asked.append(path)
                return {"sessions": answer}
        return cli_worktree._sessions(Client()), asked

    on_full, _ = read(rows)
    on_cut, asked = read(_cut(rows, "worktree"))
    assert on_full == on_cut
    assert asked == ["/api/sessions?fields=worktree&state=all"]
    assert {s["name"]: s["category"] for s in on_cut} == {
        "run": "running", "held": "hold", "done": "killed", "old": "archived"}


# --------------------------------------------------------------------------- #
# timeline/collect.py
# --------------------------------------------------------------------------- #
def test_the_timeline_documents_are_the_same_on_the_preset(tmp_path):
    now = "2099-01-01T00:00:00Z"  # inside any horizon
    rows = _full(
        {"name": "a", "status": "busy", "cwd": "/w", "project": "p", "issue": "x-1",
         "parent": None, "role": "worker", "created_at": now, "last_output_at": now,
         "last_input_at": now, "last_activity_at": now, "branch": "a-br",
         "harness": "claude", "task": "first line\nsecond"},
        {"name": "b", "status": "exited", "cwd": "/v", "created_at": now,
         "exited_at": now, "held_at": now, "delayed_at": now, "parent": "a"},
    )

    def collect_docs(answer, name):
        asked = []

        class Client:
            async def get(self, path, **params):
                asked.append(path)
                if path.startswith("/api/sessions"):
                    return {"sessions": answer}
                return {"runs": []}

        led = Ledger(tmp_path / f"{name}.sqlite3")
        col = collect.Collector(Client(), led)
        asyncio.run(col.sessions())
        return led.refs("sessions"), asked

    on_full, _ = collect_docs(rows, "full")
    on_cut, asked = collect_docs(_cut(rows, "timeline"), "cut")
    assert on_full == on_cut
    assert asked[0] == "/api/sessions?fields=timeline&state=all"
    assert on_cut["b"]["category"] == "delayed" and on_cut["a"]["branch"] == "a-br"
    assert on_cut["a"]["task"] == "first line"


# --------------------------------------------------------------------------- #
# wizard.py: the picker list, and a parent's whole row by name
# --------------------------------------------------------------------------- #
class _WizClient:
    def __init__(self, rows, single=None, fail=None):
        self.rows, self.single, self.fail, self.asked = rows, single or {}, fail, []

    def get(self, path):
        self.asked.append(path)
        if path.startswith("/api/sessions?"):
            return {"sessions": self.rows}
        if path.startswith("/api/sessions/"):
            if self.fail is not None:
                raise self.fail
            return self.single
        # The index and the paged roster (claunch-wj2xp).
        if path == "/api/mesh":
            return {"meshes": [{"name": "m", "member_count": len(self.rows)}]}
        if path == "/api/mesh/m/members":
            return {"members": [
                {"session": r["name"], "handle": "h-" + r["name"]} for r in self.rows],
                "next_cursor": None}
        return {}


def test_the_wizard_lists_the_picker_preset_and_filters_the_same():
    rows = _full(
        {"name": "p", "status": "idle", "role": "worker", "profile": "w",
         "harness": "claude", "cwd": "/w", "conversation_id": "c1"},
        {"name": "q", "status": "exited", "cwd": "/w"},
        {"name": "r", "status": "exited", "archived_at": "t", "conversation_id": "c2"},
    )

    def read(answer):
        client = _WizClient(answer)
        src = wizard.DaemonSources(client)
        return ([wizard._parent_option(s, "p") for s in src.sessions()],
                [s["name"] for s in src.resumable()], src.members("m")), client.asked

    on_full, _ = read(rows)
    on_cut, asked = read(_cut(rows, "picker"))
    assert on_full == on_cut
    assert asked[0] == "/api/sessions?fields=picker&state=all"
    assert on_cut[1] == ["p", "r"] and on_cut[2] == ["h-p"]


def test_the_wizard_reads_a_parents_whole_row_by_name():
    whole = {"name": "p", "model": "opus", "effort": "high", "args": ["--x"],
             "tools": ["Bash"], "borrow": "lend", "harness": "claude"}
    client = _WizClient(_cut(_full({"name": "p", "status": "idle"}), "picker"), single=whole)
    src = wizard.DaemonSources(client)
    assert src.session("p") == whole
    assert src.session("p") == whole  # cached: one request
    assert client.asked.count("/api/sessions/p") == 1


def test_a_parent_the_daemon_no_longer_has_inherits_nothing():
    """404: the record is gone -- it is in no list either, so the form
    inherits nothing, as when this was a scan of the full list."""
    client = _WizClient([{"name": "p", "status": "idle"}],
                        fail=daemon_client.DaemonClientError("GET: no session", status=404))
    assert wizard.DaemonSources(client).session("p") == {}


def test_a_daemon_that_cannot_answer_by_name_falls_back_to_the_picker_row():
    row = {"name": "p", "status": "idle", "profile": "w"}
    client = _WizClient([row], fail=daemon_client.DaemonClientError("GET: timed out"))
    assert wizard.DaemonSources(client).session("p") == row
