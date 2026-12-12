"""The daemon's side of the board (daemon/beads.py): a session's issues.

Three moments and one view. At creation a session with a task gets an issue
minted for it (or adopts the one its request names) and is told the id in
its opening message; at a kill a session holding active issues is wound
down — the block typed in, the turn waited for — before it is terminated; at
exit the board is swept so what it was working on goes back to ``open``.
The view is the match between a session and the board's issues, explained
per issue, which is what the rail and the Beads page draw.

``br`` never runs here: a fake runner answers the argv the daemon composes
through :func:`cli_beads.plan`, keeping an in-memory board, so the tests
pin *what the daemon asks the board to do*, and the API tests drive the
real routes over the real session manager with a stub harness.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from claude_launcher import beads_db, beads_meta, cli_beads, lineage, profile, store
from claude_launcher.daemon import beads as beads_mod
from claude_launcher.daemon import db, paths
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager
from claude_launcher.daemon.session import Session

# These tests read what a create arranged off its own answer (claunch-6qhv4).
pytestmark = pytest.mark.usefixtures("create_waits")

CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)
BEARER = {"Authorization": "Bearer sekrit"}


# --------------------------------------------------------------------------- #
# a board in memory, answering br's argv
# --------------------------------------------------------------------------- #
class FakeBr:
    """Enough of ``bd`` for the daemon: list/show/comments/dep/create/update/
    close/config, keyed by the ``--db`` the daemon names, remembering every
    call.

    The name is kept because the daemon's collaborator is still spelled ``br``
    in this module; what it models is ``bd``, the binary the daemon actually
    runs (claunch-06xx6). Two behaviours follow from that and are modelled
    below: ``config set``/``config get`` write and read a per-board value
    store, and ``init`` writes Dolt's ``embeddeddolt`` beside ``--db`` rather
    than a ``.beads/beads.db`` under the cwd.
    """

    def __init__(self):
        self.issues: dict = {}
        self.comments: dict = {}
        #: edges by the DEPENDING issue, which is where ``br`` stores them
        self.deps: dict = {}
        #: Whether ``list`` answers each row with its own ``dependencies``
        #: (``bd`` 1.3.4 does, in the stored shape ``dep list`` uses; ``br``
        #: listed counts alone). Which listing a test models is exactly what
        #: :meth:`Board.edges` picks its path on, so tests set this instead
        #: of letting one shape stand in for both. Off by default: most of
        #: the edge tests here pin the fan-out path.
        self.row_edges: bool = False
        self.calls: list = []
        #: Every ``bd init`` this fake was asked for: which database, under
        #: which issue prefix, and the Dolt directory it made.
        self.inits: list = []
        #: board database path -> {config key: value}, the way ``bd config
        #: set`` stores it (in the DATABASE, not a ``config.yaml`` line --
        #: measured)
        self.config: dict = {}
        self._n = 0

    def link(self, child: str, parent: str, kind: str = "parent-child") -> None:
        """``br dep add <child> <parent> --type <kind>`` -- the child depends."""
        self.deps.setdefault(child, []).append(
            {"issue_id": child, "depends_on_id": parent, "type": kind})
        self.issues[child]["dependency_count"] = len(self.deps[child])
        if self.row_edges:
            # bd's listing carries the edge in ``dep list``'s stored shape,
            # on the depending side -- the same rows the fan-out reads.
            self.issues[child]["dependencies"] = [
                dict(e) for e in self.deps[child]]
        self.issues[parent]["dependent_count"] = (
            self.issues[parent].get("dependent_count", 0) + 1)

    def dep_list(self, issue_id: str, opts: dict) -> list:
        """``br dep list <id> --direction … --type …``.

        The real command answers in one shape for both directions: each row
        names the depending issue (``issue_id``) and what it depends on
        (``depends_on_id``) plus the *other* end's title, status and
        priority -- which is what the detail pane prints, and why the daemon
        can draw a family without a second ``show`` per node.
        """
        direction = opts.get("--direction", "down")
        kind = opts.get("--type")
        found = []
        if direction in ("down", "both"):
            found.extend(self.deps.get(issue_id, []))
        if direction in ("up", "both"):
            for edges in self.deps.values():
                found.extend(e for e in edges if e.get("depends_on_id") == issue_id)
        out = []
        for edge in found:
            if kind and (edge.get("type") or "") != kind:
                continue
            other = (edge.get("depends_on_id") if edge.get("issue_id") == issue_id
                     else edge.get("issue_id"))
            target = self.issues.get(other) or {}
            row = dict(edge)
            row.update({"title": target.get("title", ""),
                        "status": target.get("status", ""),
                        "priority": target.get("priority")})
            out.append(row)
        return out

    def add(self, **kw) -> dict:
        iid = kw.pop("id", None)
        if iid is None:
            self._n += 1
            iid = f"t-{self._n}"
        issue = {
            "id": iid,
            "title": "",
            "status": "open",
            "priority": 2,
            "issue_type": "task",
            "assignee": None,
            "created_by": None,
            "labels": [],
            "updated_at": f"2026-08-25T00:00:{len(self.issues):02d}Z",
            "description": "",
            "dependency_count": 0,
            "dependent_count": 0,
        }
        issue.update(kw)
        self.issues[issue["id"]] = issue
        return issue

    async def __call__(self, argv, cwd):
        self.calls.append(list(argv))
        args = list(argv[1:])
        actor = None
        db = None
        while args and args[0] in ("--db", "--actor"):
            flag = args.pop(0)
            val = args.pop(0)
            if flag == "--db":
                db = val
            else:
                actor = val
        if "--json" in args:
            args.remove("--json")
        cmd, rest = args[0], args[1:]
        if cmd == "list":
            opts = _opts(rest)
            rows = list(self.issues.values())
            if "--priority" in opts:
                rows = [r for r in rows if r.get("priority") == int(opts["--priority"])]
            # ``--status`` follows **bd**'s semantics, because bd is the
            # binary this code runs (claunch-06xx6). Measured on 1.3.4:
            #   bd list --status open --status closed --all  -> only closed
            #   bd list --status open,closed --all           -> both
            # so a repeated flag keeps only the LAST value, and the comma
            # form is the only multi-status filter. The fake used to model
            # br's OR, which made the daemon's repeated-flag argv look right
            # on a board it would silently narrow. cli_beads.plan joins the
            # repeated form before the binary sees it, so what reaches here
            # is normally one comma value.
            wanted = []
            for value in _opts_all(rest, "--status"):
                wanted = [p.strip() for p in value.split(",") if p.strip()]
            if wanted:
                rows = [r for r in rows if r.get("status") in wanted]
            elif "--all" not in rest:
                rows = [r for r in rows if r.get("status") != "closed"]
            if "--assignee" in opts:
                rows = [r for r in rows if r.get("assignee") == opts["--assignee"]]
            # The count br reports is of every MATCHING issue, taken before
            # the window -- it is what a page control counts pages with.
            total = len(rows)
            offset = int(opts.get("--offset", 0))
            limit = int(opts.get("--limit", 0))
            rows = rows[offset:]
            if limit:
                rows = rows[:limit]
            return 0, json.dumps({
                "issues": rows, "total": total,
                "offset": offset, "limit": limit,
            }), ""
        if cmd == "count":
            # ``bd count --json`` -> ``{"count": N, "schema_version": 1}``
            # (measured on 1.3.4), and it is NOT the same filter language
            # ``list`` speaks:
            #
            #   --status open --status closed   list 1 / count 1  (last wins)
            #   --status open,closed            list 4 / count 0  (!!!)
            #   --status open                   list 3 / count 3
            #
            # So the fake matches a comma value against NOTHING, which is
            # what bd does -- a fake that ORed it would let the daemon's
            # total ship at 0 while every test stayed green.
            # ``--all`` is not accepted here (bd: rc=1 "unknown flag"), and
            # its default range is the whole board.
            if "--all" in rest:
                return 1, "", "unknown flag: --all"
            opts = _opts(rest)
            rows = list(self.issues.values())
            if "--priority" in opts:
                rows = [r for r in rows if r.get("priority") == int(opts["--priority"])]
            for value in _opts_all(rest, "--status"):
                if "," in value:
                    return 0, json.dumps(
                        {"count": 0, "schema_version": 1}), ""
                rows = [r for r in rows if r.get("status") == value]
            if "--assignee" in opts:
                rows = [r for r in rows if r.get("assignee") == opts["--assignee"]]
            return 0, json.dumps({"count": len(rows), "schema_version": 1}), ""
        if cmd == "show":
            i = self.issues.get(rest[0])
            return (0, json.dumps([i]), "") if i else (1, "", f"no issue {rest[0]}")
        if cmd == "search":
            # Substring over id, title and description — with the real
            # ``br``'s defaults, which are the whole point of this branch
            # (claunch-w3wrk.1): closed issues are HIDDEN unless ``--all``
            # is given (and ``hidden_closed_count`` says how many), and the
            # window is 50 rows unless ``--limit`` says otherwise (``0``
            # means unlimited). An earlier version of this fake answered
            # "everything, always", so the daemon's text-search fallback
            # shipped without ``--all`` and stayed green.
            opts = _opts(rest[1:])
            needle = (rest[0] if rest else "").lower()
            matched = [
                r for r in self.issues.values()
                if needle in (r.get("id") or "").lower()
                or needle in (r.get("title") or "").lower()
                or needle in (r.get("description") or "").lower()
            ]
            wanted = _opts_all(rest, "--status")
            hidden = 0
            if wanted:
                rows = [r for r in matched if r.get("status") in wanted]
            elif "--all" in rest:
                rows = matched
            else:
                rows = [r for r in matched if r.get("status") != "closed"]
                hidden = len(matched) - len(rows)
            limit = int(opts.get("--limit", 50))
            offset = int(opts.get("--offset", 0))
            total = len(rows)
            rows = rows[offset:]
            if limit:
                rows = rows[:limit]
            return 0, json.dumps({
                "issues": rows,
                "hidden_closed_count": hidden,
                "limit": limit,
                "offset": offset,
                "has_more": offset + len(rows) < total,
            }), ""
        if cmd == "dep":
            if rest[0] == "list":
                return 0, json.dumps(self.dep_list(rest[1], _opts(rest[2:]))), ""
            if rest[0] == "add":
                child, parent = rest[1], rest[2]
                missing = [i for i in (child, parent) if i not in self.issues]
                if missing:
                    return 1, "", f"no issue {missing[0]}"
                kind = _opts(rest[3:]).get("--type", "blocks")
                self.link(child, parent, kind)
                return 0, json.dumps({"ok": True}), ""
            return 1, "", f"fake br has no dep {rest[0]}"
        if cmd == "comments":
            # bd spells the READ as ``comments <id>`` and the WRITE as
            # ``comments add <id> <text>`` -- there is no ``comments list``
            # (measured: rc=1 on bd 1.3.4). The daemon composes ``comments
            # <id>`` since claunch-06xx6; a fake that still says ``list``
            # crashes on ``rest[2]`` for the read.
            if rest[0] != "add":
                return 0, json.dumps(self.comments.get(rest[0], [])), ""
            iid, text = rest[1], rest[2]
            if iid not in self.issues:
                return 1, "", f"no issue {iid}"
            self.comments.setdefault(iid, []).append({"author": actor, "text": text})
            return 0, json.dumps({"ok": True}), ""
        if cmd == "create":
            opts = _opts(rest[1:])
            issue = self.add(
                title=rest[0],
                issue_type=opts.get("--type", "task"),
                priority=int(opts.get("--priority", 2)),
                labels=(opts.get("--labels") or "").split(",") if opts.get("--labels") else [],
                assignee=opts.get("--assignee"),
                description=opts.get("--description", ""),
                created_by=actor,
            )
            return 0, json.dumps(issue), ""
        if cmd == "update":
            i = self.issues.get(rest[0])
            if not i:
                return 1, "", f"no issue {rest[0]}"
            opts = _opts(rest[1:])
            if "--status" in opts:
                i["status"] = opts["--status"]
            if "--assignee" in opts:
                i["assignee"] = opts["--assignee"]
            # ``--add-label``/``--remove-label`` are repeatable (bd's help
            # spells each value "label(s)"), which is how the write routes and
            # ``claunch beads update`` add and drop labels without replacing
            # the rest.
            added = _opts_all(rest[1:], "--add-label")
            removed = _opts_all(rest[1:], "--remove-label")
            if added or removed:
                labels = list(i.get("labels") or [])
                for value in added:
                    for label in value.split(","):
                        label = label.strip()
                        if label and label not in labels:
                            labels.append(label)
                for value in removed:
                    for label in value.split(","):
                        label = label.strip()
                        labels = [held for held in labels if held != label]
                i["labels"] = labels
            if "--description" in opts:
                # br 0.7's guard: a non-empty description is not cleared or
                # cut below half its length without --force.
                old, new = i.get("description") or "", opts["--description"]
                if old and len(new) * 2 < len(old) and "--force" not in rest:
                    return 4, json.dumps({"error": {
                        "code": "VALIDATION_FAILED",
                        "message": "refusing to overwrite non-empty "
                                   "'description' without --force",
                    }}), ""
                i["description"] = new
            return 0, json.dumps([i]), ""
        if cmd == "close":
            i = self.issues.get(rest[0])
            if not i:
                return 1, "", f"no issue {rest[0]}"
            i["status"] = "closed"
            i["close_reason"] = _opts(rest[1:]).get("--reason")
            return 0, json.dumps([i]), ""
        if cmd == "init":
            # ``bd init --db <path>`` writes Dolt's ``embeddeddolt`` DIRECTORY
            # beside the path it was given, wherever that is -- measured
            # (claunch-06xx6). Nothing is moved afterwards, so this fake makes
            # the same directory; a test that reads ``.beads/beads.db`` is
            # reading br's layout and would be measuring the old binary.
            made = (Path(db).parent / "embeddeddolt" if db
                    else Path(cwd) / ".beads" / "beads.db")
            self.inits.append({
                "cwd": str(cwd), "prefix": _opts(rest).get("--prefix"),
                "made": str(made),
            })
            if made.exists():
                return 1, "", "Error: Found existing Dolt database"
            made.mkdir(parents=True, exist_ok=True)
            return 0, json.dumps({"ok": True}), ""
        if cmd == "config":
            # ``bd config set <key> <value>`` / ``bd config get <key>``. The
            # value lives in the board's DATABASE (measured: no config.yaml
            # line), and ``get`` exits 0 in BOTH cases -- answering
            # ``<key> (not set)`` when it was never set. claunch's caller
            # reads that text, so a fake that exited 1 on a miss would let a
            # broken "ask before declaring" path stay green.
            key = rest[1] if len(rest) > 1 else None
            store = self.config.setdefault(db, {})
            if rest[0] == "get":
                if key in store:
                    return 0, store[key], ""
                return 0, f"{key} (not set)", ""
            if rest[0] == "set":
                store[key] = rest[2] if len(rest) > 2 else ""
                return 0, "", ""
            return 1, "", f"unknown config subcommand {rest[0]}"
        return 1, "", f"unknown command {cmd}"


#: Both spellings the real ``br`` accepts for a long option's value:
#: ``--flag value`` and ``--flag=value``. The second is what
#: :func:`claude_launcher.cli_beads.bind_text_values` writes for a value
#: that begins with ``-``, so a fake that read only the first would stop
#: seeing every description the daemon composes with front matter on it.
def _opt_pairs(args):
    """``(flag, value)`` for each long option in ``args``, in order.

    A token that is itself an option is never taken as the previous option's
    value: ``--all --limit 5`` is a bare flag followed by a valued one, and
    reading it as ``{"--all": "--limit"}`` swallowed the limit entirely —
    which is how the fake came to answer every search with the whole board
    (claunch-w3wrk.1).
    """
    pairs = []
    i = 0
    while i < len(args):
        token = args[i]
        if token.startswith("--") and "=" in token:
            flag, value = token.split("=", 1)
            pairs.append((flag, value))
        elif (
            token.startswith("--")
            and i + 1 < len(args)
            and not args[i + 1].startswith("--")
        ):
            pairs.append((token, args[i + 1]))
            i += 1
        i += 1
    return pairs


def _opts_all(args, flag):
    """Every value given for a repeatable flag, in order."""
    return [value for name, value in _opt_pairs(args) if name == flag]


def _opts(args):
    return dict(_opt_pairs(args))


async def _until(predicate, *, budget: float = 5.0) -> None:
    """Yield to the loop until ``predicate()`` holds.

    The board's ``br`` path hops to a worker thread for its file checks
    (claunch-0ephi.4), so a background read reaches the runner after a few
    loop turns and a worker's answer, not after a fixed number of
    ``sleep(0)`` yields.
    """
    deadline = asyncio.get_running_loop().time() + budget
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "condition never held"
        await asyncio.sleep(0.005)


@pytest.fixture
def repo(tmp_path):
    """A directory with a board in it (the db file is all the daemon checks)."""
    root = tmp_path / "repo"
    (root / ".beads").mkdir(parents=True)
    (root / ".beads" / "beads.db").write_bytes(b"")
    return root


def _board(br: FakeBr, root: Path) -> beads_mod.Board:
    return beads_mod.Board(br, root_for=lambda cwd: root if cwd else None)


async def beads_get(client, path: str, headers=None, budget: float = 120.0):
    """GET a cached read model until its computation has finished.

    ``/api/beads/settings`` and ``/api/beads/connection`` answer at once from a
    cache the daemon computes in a background task (claunch-z0lu6): the first
    answer says ``computing`` and carries no rows. Not waiting is the route's
    contract; asking again is the SCREEN's, and this is the test's half of it.
    Returns the answer that has the rows, so a caller reads it like any other.

    The budget is WALL CLOCK, not a count of polls: how long the computation
    takes depends on the board (one ``bd`` fork per board, against whatever a
    cold start costs), and a poll count tuned to the fast case gave up on the
    slow one and handed back a ``computing`` answer that read as empty.
    """
    headers = BEARER if headers is None else headers
    deadline = asyncio.get_running_loop().time() + budget
    resp = await client.get(path, headers=headers)
    while True:
        doc = await resp.json()
        if not doc.get("computing"):
            return resp
        if asyncio.get_running_loop().time() > deadline:
            return resp
        await asyncio.sleep(0.02)
        resp = await client.get(path, headers=headers)


def _sdef(name: str, cwd: Path, **kw) -> SessionDef:
    return SessionDef(name=name, harness="py", cwd=str(cwd), **kw)


class _Sess:
    """A session as the board sees it: a definition and a status."""

    def __init__(self, sdef, status="idle", exit_code=None):
        self.sdef = sdef
        self._status = status
        self.exit_code = exit_code
        self.exited = status == "exited"

    def status(self):
        return self._status


# --------------------------------------------------------------------------- #
# the pure rules
# --------------------------------------------------------------------------- #
def test_issue_refs_reads_the_workflows_convention():
    assert beads_mod.issue_refs("do it\nissue: claunch-2a3.", None, "issue: x-1") == [
        "claunch-2a3", "x-1",
    ]
    assert beads_mod.issue_refs("no reference here") == []


def test_issue_refs_skips_the_regex_when_no_text_can_match(monkeypatch):
    # claunch-n9405: the issue-detail path ran the ISSUE_REF regex over every
    # session's task text. The "issue:" pre-check must keep the regex off text
    # that cannot name an issue -- the scan is the function that wraps it.
    scanned = []
    real = beads_mod._scan_issue_refs
    monkeypatch.setattr(
        beads_mod, "_scan_issue_refs",
        lambda text: scanned.append(text) or real(text),
    )
    assert beads_mod.issue_refs(
        "no reference here", None, "a task\nwith no refs", "",
    ) == []
    assert scanned == []


def test_issue_refs_does_not_match_a_partial_word():
    # "subissue:" contains the "issue:" substring, so the pre-check passes and
    # the scan runs, but ISSUE_REF's `\b` boundary means it is not a match.
    # Pinning this keeps a future pattern change from silently invalidating the
    # pre-check's equivalence.
    assert beads_mod.issue_refs("subissue: x-1") == []


def test_issue_refs_scans_and_dedupes_when_issue_is_present():
    # Text that does contain "issue:" is scanned exactly as before: first
    # mention first, deduped across texts.
    assert beads_mod.issue_refs(
        "issue: a-1\nissue: b-2", "issue: a-1",
    ) == ["a-1", "b-2"]


def test_match_explains_each_link_and_orders_the_linked_issue_first():
    rows = [
        {"id": "a", "status": "open", "assignee": "s1", "updated_at": "2026-01-01T00:00:00Z"},
        {"id": "b", "status": "in_progress", "created_by": "s1", "updated_at": "2026-01-02T00:00:00Z"},
        {"id": "c", "status": "closed", "assignee": "s1", "updated_at": "2026-01-03T00:00:00Z"},
        {"id": "d", "status": "open", "assignee": "s2"},
        {"id": "e", "status": "open"},
        {"id": "f", "status": "in_ready", "created_by": "s1", "updated_at": "2026-01-04T00:00:00Z"},
    ]
    got = beads_mod.match(rows, "s1", issue="c", task="see issue: e")
    assert [i["id"] for i in got] == ["c", "b", "f", "a", "e"]
    via = {i["id"]: i["via"] for i in got}
    assert via["c"] == ["link", "assignee"]
    assert via["b"] == ["created_by"]
    assert via["f"] == ["created_by"]
    assert via["e"] == ["task"]
    assert "d" not in via


def test_issue_title_is_the_first_real_line_trimmed():
    assert beads_mod.issue_title("\n# Fix the thing\nmore") == "Fix the thing"
    assert beads_mod.issue_title("x" * 200).endswith("…")
    assert len(beads_mod.issue_title("x" * 200)) == beads_mod.DEFAULT_TITLE_LIMIT
    assert beads_mod.issue_title("   ") == ""


def test_sweep_plan_returns_in_progress_to_open_and_closes_untouched_placeholders():
    mine = [
        {"id": "w", "status": "in_progress", "assignee": "s1"},
        {"id": "r", "status": "in_review", "assignee": "s1"},
        {"id": "q", "status": "in_ready", "assignee": "s1"},
        {"id": "p", "status": "open", "assignee": "s1", "created_by": "s1",
         "labels": ["session", "user"]},
        {"id": "h", "status": "open", "assignee": "s1", "created_by": "lead",
         "labels": ["leader"]},
        {"id": "o", "status": "in_progress", "assignee": "s2"},
    ]
    plan = beads_mod.sweep_plan(mine, "s1", exit_code=0)
    assert plan == [
        ["comments", "add", "w",
         "SESSION ENDED: s1 exited (code 0); returned to open by the claunch "
         "daemon — reassign or resume"],
        ["update", "w", "--status", "open"],
        ["close", "p", "--reason", "session s1 ended (code 0) before taking this up"],
    ]
    assert not any("q" in step for step in plan)


def test_sweep_plan_marks_orphaned_followups_and_releases_self_queued_ones():
    """A session's exit also settles the follow-ups IT filed, not just what it
    was assigned: one nobody picked up gets a marker the leader's 3-day sweep
    can key on, one it queued to itself is let go so it does not sit
    invisibly stuck to a name that cannot answer."""
    mine = [
        {"id": "orphan-open", "status": "open", "created_by": "s1"},
        {"id": "orphan-ready", "status": "in_ready", "created_by": "s1"},
        {"id": "self-open", "status": "open", "assignee": "s1",
         "created_by": "s1", "labels": ["found"]},
        {"id": "self-ready", "status": "in_ready", "assignee": "s1",
         "created_by": "s1"},
        # untouched: someone else's follow-up, and one already past triage
        {"id": "others", "status": "open", "created_by": "lead"},
        {"id": "in-review", "status": "in_review", "assignee": "s1",
         "created_by": "s1"},
    ]
    plan = beads_mod.sweep_plan(mine, "s1", exit_code=1)
    assert plan == [
        ["comments", "add", "orphan-open",
         "SESSION ENDED: creator s1 exited (code 1); follow-up left "
         "unassigned (ORPHANED FOLLOW-UP)"],
        ["comments", "add", "orphan-ready",
         "SESSION ENDED: creator s1 exited (code 1); follow-up left "
         "unassigned (ORPHANED FOLLOW-UP)"],
        ["comments", "add", "self-open",
         "SESSION ENDED: creator s1 exited (code 1); self-queued follow-up "
         "released to the pool (SELF-QUEUE RELEASED)"],
        ["update", "self-open", "--assignee", ""],
        ["comments", "add", "self-ready",
         "SESSION ENDED: creator s1 exited (code 1); self-queued follow-up "
         "released to the pool (SELF-QUEUE RELEASED)"],
        ["update", "self-ready", "--assignee", ""],
    ]


def test_sweep_plan_releases_a_follow_up_delegated_to_the_exiting_child():
    """A parent's wrapup hands a follow-up it filed to a live child
    (``--assignee <child>`` plus the ``delegated`` label, claunch-zc5ga).
    If the child exits before it takes the row up, the row is neither the
    child's creation nor anything it moved to in_progress -- without this
    branch it stayed ``open`` under a name that can no longer answer, with no
    marker for anyone to key on. Rows that only happen to be assigned to the
    child (a leader's queue, no ``delegated`` label) are left as before."""
    mine = [
        {"id": "delegated-open", "status": "open", "assignee": "kid",
         "created_by": "parent", "labels": ["found", "delegated"]},
        {"id": "delegated-ready", "status": "in_ready", "assignee": "kid",
         "created_by": "parent", "labels": ["handoff", "delegated"]},
        # untouched: a leader-queued row, and a delegated row already taken up
        # (in_progress goes back to open through the first branch instead)
        {"id": "queued", "status": "open", "assignee": "kid",
         "created_by": "lead", "labels": ["leader"]},
    ]
    plan = beads_mod.sweep_plan(mine, "kid", exit_code=0)
    note = ("SESSION ENDED: delegate kid exited (code 0) before taking this "
            "up; delegated follow-up released to the pool (DELEGATION RELEASED)")
    assert plan == [
        ["comments", "add", "delegated-open", note],
        ["update", "delegated-open", "--assignee", "", "--remove-label", "delegated"],
        ["comments", "add", "delegated-ready", note],
        ["update", "delegated-ready", "--assignee", "", "--remove-label", "delegated"],
    ]


def test_self_queued_release_does_not_conflict_with_the_placeholder_close():
    """The two branches are told apart by the ``session`` label alone -- both
    are ``open``, self-assigned, and created by the exited session."""
    mine = [
        {"id": "placeholder", "status": "open", "assignee": "s1",
         "created_by": "s1", "labels": ["session", "user"]},
        {"id": "self-queued", "status": "open", "assignee": "s1",
         "created_by": "s1", "labels": ["found"]},
    ]
    plan = beads_mod.sweep_plan(mine, "s1", exit_code=0)
    assert plan == [
        ["close", "placeholder", "--reason",
         "session s1 ended (code 0) before taking this up"],
        ["comments", "add", "self-queued",
         "SESSION ENDED: creator s1 exited (code 0); self-queued follow-up "
         "released to the pool (SELF-QUEUE RELEASED)"],
        ["update", "self-queued", "--assignee", ""],
    ]


def test_a_joiners_exit_does_not_return_the_holders_issue_to_open():
    """The sweep acts on what a session was ASSIGNED, and a joiner never was.

    Worth pinning rather than reading off the code: a joiner's issue is
    linked to it (its rail shows it, its opening block names it), so every
    view says the issue is "its" — and an exit that swept on that view would
    quietly take a running session's work back to open.
    """
    mine = [
        # the joiner is on this issue, but somebody else holds it
        {"id": "shared", "status": "in_progress", "assignee": "holder",
         "via": ["link"]},
        # ...and this one really is the joiner's own
        {"id": "own", "status": "in_progress", "assignee": "w2"},
    ]
    plan = beads_mod.sweep_plan(mine, "w2", exit_code=0)
    assert [p[1] for p in plan if p[0] == "update"] == ["own"]
    assert not any("shared" in step for step in plan)


def test_the_winddown_block_names_the_issues_and_the_grace():
    text = beads_mod.compose_winddown(
        "s7", [{"id": "x-1", "status": "in_progress", "title": "Do it"}], 90
    )
    assert "- x-1 [in_progress] Do it" in text
    assert "after 90s regardless" in text
    assert "in_review" in text and "HANDOFF" in text
    assert "close" not in text.lower().replace("closest", "")  # closing stays the leader's


# --------------------------------------------------------------------------- #
# the board, through the fake br
# --------------------------------------------------------------------------- #
def test_every_br_call_names_the_board_and_stamps_the_actor(repo):
    br = FakeBr()
    board = _board(br, repo)

    async def run():
        sess = _Sess(_sdef("s3", repo, task="Build the widget"))
        made = await board.ensure_issue(sess, body={"task": "Build the widget"}, parent=None)
        # Equality, not containment: the report IS the contract the CLI and
        # the web read back, so a key appearing or vanishing is a change to
        # be made on purpose. ``from_issue_text`` says which of the two boxes
        # the issue was written from.
        assert made == {
            "issue": "t-1", "created": True, "mode": beads_mod.MINTED,
            "held_by": None, "from_issue_text": False,
            "why": "minted from the opening task",
        }
        create = br.calls[-1]
        assert create[:5] == ["bd", "--db", str(repo / ".beads" / "beads.db"), "--actor", "s3"]
        assert create[5:7] == ["create", "Build the widget"]
        assert "--json" in create

    asyncio.run(run())


def test_a_task_mints_an_issue_assigned_and_labelled_by_origin(repo):
    br = FakeBr()
    board = _board(br, repo)

    async def run():
        me = _Sess(_sdef("s3", repo))
        made = await board.ensure_issue(
            me, body={"task": "First line is the title\n\nand the body"}, parent=None
        )
        issue = br.issues[made["issue"]]
        assert issue["title"] == "First line is the title"
        assert issue["assignee"] == "s3"
        assert issue["created_by"] == "s3"
        assert issue["labels"] == ["session", "user"]
        assert "## 목표" in issue["description"] and "## 출처" in issue["description"]
        assert "operator (new session)" in issue["description"]

        kid = _Sess(_sdef("s4", repo, parent="s3"))
        made = await board.ensure_issue(kid, body={"task": "child work"}, parent="s3")
        assert br.issues[made["issue"]]["labels"] == ["session", "leader"]
        assert "session s3 (spawn)" in br.issues[made["issue"]]["description"]

    asyncio.run(run())


def test_a_request_naming_a_free_issue_takes_it_instead_of_minting(repo):
    br = FakeBr()
    br.add(id="claunch-9", title="written by the leader, unassigned")
    board = _board(br, repo)

    async def run():
        me = _Sess(_sdef("w1", repo))
        made = await board.ensure_issue(
            me, body={"task": "go", "context": "issue: claunch-9"}, parent="lead"
        )
        assert made["issue"] == "claunch-9" and made["created"] is False
        assert made["mode"] == beads_mod.TAKE and made["held_by"] is None
        assert br.issues["claunch-9"]["assignee"] == "w1"
        assert len(br.issues) == 1  # nothing minted

        # an unknown id is not adopted -- and no longer passes as "no issue":
        # the board was read and does not hold it (claunch-z7b0n, W1)
        with pytest.raises(beads_mod.IssueNotOnBoard, match="'nope-1' is not on the board"):
            await board.ensure_issue(
                _Sess(_sdef("w2", repo)), body={"task": "go", "issue": "nope-1"},
                parent=None,
            )
        assert len(br.issues) == 1  # nothing minted in its place

    asyncio.run(run())


class _StaleListBr(FakeBr):
    """A board whose listing lacks some issues its ``show`` answers
    (claunch-h4w6m: the cached listing lacked an issue made eighteen hours
    before), and whose ``show`` can fail with a non-"not found" error."""

    def __init__(self, hidden=(), show_error=""):
        super().__init__()
        self.hidden = set(hidden)
        self.show_error = show_error

    async def __call__(self, argv, cwd):
        words = [a for a in argv[1:] if a != "--json"]
        while words and words[0] in ("--db", "--actor"):
            words = words[2:]
        if words[:1] == ["show"] and self.show_error:
            return 1, "", self.show_error
        code, out, err = await super().__call__(argv, cwd)
        if words[:1] == ["list"] and code == 0 and self.hidden:
            doc = json.loads(out)
            keep = lambda rows: [r for r in rows if r.get("id") not in self.hidden]  # noqa: E731
            if isinstance(doc, list):
                doc = keep(doc)
            else:
                doc = {k: keep(v) if k in ("issues", "items") and isinstance(v, list) else v
                       for k, v in doc.items()}
            out = json.dumps(doc)
        return code, out, err


def test_an_issue_missing_from_the_cached_listing_is_read_before_a_refusal(repo, caplog):
    """claunch-h4w6m: the refusal was decided on the cached listing alone."""
    br = _StaleListBr(hidden={"sz-hgn"})
    br.add(id="sz-hgn", title="made long ago")
    board = _board(br, repo)

    async def run():
        made = await board.ensure_issue(
            _Sess(_sdef("w1", repo)), body={"task": "go", "issue": "sz-hgn"}, parent=None)
        assert made["issue"] == "sz-hgn" and made["mode"] == beads_mod.TAKE
        assert br.issues["sz-hgn"]["assignee"] == "w1"

    with caplog.at_level("WARNING", logger=beads_mod.log.name):
        asyncio.run(run())
    said = [r.getMessage() for r in caplog.records if "claunch-h4w6m" in r.getMessage()]
    assert said and "lacked issue 'sz-hgn'" in said[0] and "listing 0 rows" in said[0]
    assert "board read local" in said[0]


def test_an_issue_neither_listed_nor_shown_is_still_refused(repo):
    br = _StaleListBr(hidden={"sz-other"})
    br.add(id="sz-other", title="another")
    board = _board(br, repo)

    async def run():
        with pytest.raises(beads_mod.IssueNotOnBoard, match="'sz-nope' is not on the board"):
            await board.ensure_issue(
                _Sess(_sdef("w1", repo)), body={"task": "go", "issue": "sz-nope"},
                parent=None)

    asyncio.run(run())


def test_an_unreadable_show_reports_the_issue_unsettled_instead_of_refusing(repo):
    br = _StaleListBr(hidden={"sz-hgn"}, show_error="database is locked")
    br.add(id="sz-hgn", title="made long ago")
    board = _board(br, repo)

    async def run():
        unsettled: dict = {}
        made = await board.ensure_issue(
            _Sess(_sdef("w1", repo)), body={"task": "go", "issue": "sz-hgn"},
            parent=None, unsettled=unsettled)
        assert made is None
        assert unsettled["issue"] == "sz-hgn" and "database is locked" in unsettled["why"]
        assert br.issues["sz-hgn"].get("assignee") in (None, "")

    asyncio.run(run())


class _RemoteCopy:
    """The relay to another machine's copy of a board (beads.remote): its
    listing and its ``get`` hold only ``ids``; anything else is bd serve's
    404 for an unknown issue, as the relay carries it home."""

    def __init__(self, ids=()):
        self.ids = set(ids)
        self.calls: list = []

    async def __call__(self, machine, path, body):
        self.calls.append(body)
        if body["op"] == "list":
            return {"items": [{"id": i, "status": "open"} for i in sorted(self.ids)],
                    "has_more": False}
        if body["op"] == "get":
            iid = body["payload"]["id"]
            if iid in self.ids:
                return {"id": iid, "status": "open"}
            raise RuntimeError("bd serve answered 404: no issue or wisp with that id")
        return {}


def _remote_board(br, root, link):
    return beads_mod.Board(br, root_for=lambda cwd: root if cwd else None,
                           remote_for=lambda name: "other-host", remote_transport=link)


def test_an_issue_only_on_the_local_board_is_not_refused_for_a_remote_copy(repo, caplog):
    """claunch-h4w6m: beads.remote sent the daemon to another machine's copy,
    a separate database that lacked the issue the local board holds."""
    br = FakeBr()
    br.add(id="sz-hgn", title="on the local board only")
    link = _RemoteCopy()
    board = _remote_board(br, repo, link)

    async def run():
        unsettled: dict = {}
        made = await board.ensure_issue(
            _Sess(_sdef("w1", repo)), body={"task": "go", "issue": "sz-hgn"},
            parent=None, unsettled=unsettled)
        assert made is None
        assert unsettled["issue"] == "sz-hgn"
        assert "local board" in unsettled["why"] and "other-host" in unsettled["why"]
        assert br.issues["sz-hgn"].get("assignee") in (None, "")

    with caplog.at_level("WARNING", logger=beads_mod.log.name):
        asyncio.run(run())
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "has a local board at" in text and "beads.remote" in text


def test_an_issue_on_neither_copy_is_refused(repo):
    br = FakeBr()
    board = _remote_board(br, repo, _RemoteCopy())

    async def run():
        with pytest.raises(beads_mod.IssueNotOnBoard):
            await board.ensure_issue(
                _Sess(_sdef("w1", repo)), body={"task": "go", "issue": "sz-nope"},
                parent=None)

    asyncio.run(run())


def test_a_remote_miss_with_no_local_board_is_unsettled(tmp_path):
    root = tmp_path / "bare"
    root.mkdir()
    board = _remote_board(FakeBr(), root, _RemoteCopy())

    async def run():
        unsettled: dict = {}
        made = await board.ensure_issue(
            _Sess(_sdef("w1", root)), body={"task": "go", "issue": "sz-hgn"},
            parent=None, unsettled=unsettled)
        assert made is None and "no local board" in unsettled["why"]

    asyncio.run(run())


def test_the_remote_shadow_warning_is_said_once_per_board(repo, caplog):
    board = _remote_board(FakeBr(), repo, _RemoteCopy())
    with caplog.at_level("WARNING", logger=beads_mod.log.name):
        assert board.warn_remote_shadow(repo) is True
        assert board.warn_remote_shadow(repo) is True
        board.backend_for(repo)
    said = [r for r in caplog.records if "has a local board at" in r.getMessage()]
    assert len(said) == 1
    assert _board(FakeBr(), repo).warn_remote_shadow(repo) is False


class _Manager:
    """Only what ``adoption`` asks a manager: get(name) -> session, or raise."""

    def __init__(self, **sessions):
        self._by_name = sessions

    def get(self, name):
        if name not in self._by_name:
            raise KeyError(name)
        return self._by_name[name]


def test_adoption_takes_a_free_or_dead_issue_and_only_joins_a_live_holder():
    live = lambda name: {"s1": True, "gone": False}.get(name)  # noqa: E731

    assert beads_mod.adoption({}, session="w1", running=live)["mode"] == beads_mod.TAKE
    assert beads_mod.adoption(
        {"assignee": ""}, session="w1", running=live
    )["mode"] == beads_mod.TAKE
    # already mine: taken, and with no holder to report
    mine = beads_mod.adoption({"assignee": "w1"}, session="w1", running=live)
    assert mine["mode"] == beads_mod.TAKE and mine["held_by"] is None
    # a session of ours that has exited: its sweep already let go
    dead = beads_mod.adoption({"assignee": "gone"}, session="w1", running=live)
    assert dead["mode"] == beads_mod.TAKE and dead["held_by"] == "gone"
    # a running session: joined, never taken
    held = beads_mod.adoption({"assignee": "s1"}, session="w1", running=live)
    assert held["mode"] == beads_mod.JOIN and held["held_by"] == "s1"
    # a name the daemon knows nothing about (a human, another machine)
    other = beads_mod.adoption({"assignee": "alice"}, session="w1", running=live)
    assert other["mode"] == beads_mod.JOIN and other["held_by"] == "alice"


def test_an_issue_a_running_session_holds_is_joined_and_the_assignment_stands(repo):
    br = FakeBr()
    br.add(id="claunch-9", title="the leader's own", assignee="lead")
    board = _board(br, repo)
    mgr = _Manager(lead=_Sess(_sdef("lead", repo), status="busy"))

    async def run():
        made = await board.ensure_issue(
            _Sess(_sdef("w1", repo)),
            body={"task": "go", "issue": "claunch-9"}, parent="lead", manager=mgr,
        )
        assert made["mode"] == beads_mod.JOIN and made["held_by"] == "lead"
        # the board was NOT written with a new assignee...
        assert br.issues["claunch-9"]["assignee"] == "lead"
        assert not any(
            c[:2] == ["update", "claunch-9"] or "--assignee" in c for c in br.calls
        )
        # ...but the join is on the record, so a later reader sees both
        text = br.comments["claunch-9"][0]["text"]
        assert text.startswith("JOINED: session w1")
        assert "lead" in text and "assignee left unchanged" in text

    asyncio.run(run())


def test_an_issue_held_by_an_exited_session_is_taken_over(repo):
    br = FakeBr()
    br.add(id="claunch-9", title="orphaned", assignee="old")
    board = _board(br, repo)
    mgr = _Manager(old=_Sess(_sdef("old", repo), status="exited", exit_code=0))

    async def run():
        made = await board.ensure_issue(
            _Sess(_sdef("w1", repo)),
            body={"task": "go", "issue": "claunch-9"}, parent=None, manager=mgr,
        )
        assert made["mode"] == beads_mod.TAKE and made["held_by"] == "old"
        assert br.issues["claunch-9"]["assignee"] == "w1"
        assert "claunch-9" not in br.comments

    asyncio.run(run())


def test_beads_false_is_the_no_issue_answer(repo):
    br = FakeBr()
    br.add(id="claunch-9", title="named but declined")
    board = _board(br, repo)

    async def run():
        for answer in (False, "none", "none-auto"):
            br.calls.clear()
            assert await board.ensure_issue(
                _Sess(_sdef("w1", repo)),
                body={"task": "go", "issue": "claunch-9", "beads": answer},
                parent=None,
            ) is None, answer
            assert br.calls == [], answer

    asyncio.run(run())


def test_the_two_no_issue_answers_are_read_from_one_key():
    """Both leave the board untouched, so nothing downstream of the mint can
    tell them apart -- and they are opposite instructions to the session.
    Reading them in one place is what keeps the code that skips the mint and
    the code that writes the opening block from disagreeing about what the
    operator said.
    """
    mode = beads_mod.none_mode
    assert mode({"beads": False}) == beads_mod.NONE_WAIT
    assert mode({"beads": "none"}) == beads_mod.NONE_WAIT   # the form's value
    assert mode({"beads": "none-auto"}) == beads_mod.NONE_AUTO
    assert mode({"beads": " None-Auto "}) == beads_mod.NONE_AUTO
    # not a no-issue answer at all
    assert mode({}) is None
    assert mode({"beads": True}) is None
    assert mode({"task": "go", "issue": "x-1"}) is None


def test_a_terminal_less_workflow_answers_no_issue_by_itself():
    """What the caller's silence means for a one-shot analysis session.

    gds6 stopped sending the answer on 2026-10-12 (0748d3ca) and the daemon
    kept minting an issue from the task until it did: the session then carried
    "keep its status current" into an opening that forbids terminal commands,
    and a wind-down block for a turn it had already spent. The answer now
    comes from the workflow, so a caller that forgets costs nothing.
    """
    fill = beads_mod.default_board_answer

    body = {"task": "extract this", "workflow": "gds-job-v2"}
    assert fill(body) == beads_mod.NONE_WAIT
    assert beads_mod.none_mode(body) == beads_mod.NONE_WAIT

    # The request's own answer wins on either side.
    kept = {"task": "go", "workflow": "gds-job-v2", "beads": True}
    assert fill(kept) is None and "beads" in kept and kept["beads"] is True
    no_issue = {"task": "go", "workflow": "gds-job-v2", "beads": False}
    assert fill(no_issue) is None
    named = {"task": "go", "workflow": "gds-job-v2", "issue": "claunch-9"}
    assert fill(named) is None and "beads" not in named
    written = {"task": "go", "workflow": "gds-job-v2", "issue_text": "spec"}
    assert fill(written) is None and "beads" not in written

    # Every other workflow is left exactly as it was.
    other = {"task": "go", "workflow": "improv-worker-v2"}
    assert fill(other) is None and "beads" not in other
    assert fill({"task": "go"}) is None


def test_a_job_session_mints_nothing_even_with_no_answer_from_the_caller(repo):
    br = FakeBr()
    board = _board(br, repo)

    async def run():
        body = {"task": "extract this", "workflow": "gds-job-v2"}
        beads_mod.default_board_answer(body)
        assert await board.ensure_issue(
            _Sess(_sdef("job-abc", repo)), body=body, parent=None,
        ) is None
        assert br.calls == []                  # nothing minted, nothing read

        # The same task without the workflow still gets its issue: the rule is
        # about who runs the session, not about what the task says.
        plain = {"task": "extract this"}
        made = await board.ensure_issue(
            _Sess(_sdef("w1", repo)), body=plain, parent=None,
        )
        assert made and made["mode"] == beads_mod.MINTED

    asyncio.run(run())


def test_a_prose_issue_reference_is_not_an_answer_for_a_job_session(repo):
    """A task that names an id in prose does not opt the job session back in.

    gds-job-v2 tasks carry ``issue: <id>`` to say what the analysis is about, and
    ``adopt_input_issue`` reads exactly that line as a board answer. Here it
    must not: only the body's fields answer, because an adopted issue puts
    "keep its status current" back into an opening that forbids terminal
    commands and the wind-down block back into the exit.
    """
    br = FakeBr()
    br.add(id="claunch-9", title="the analysis this job serves")
    board = _board(br, repo)

    async def run():
        body = {"task": "extract this\nissue: claunch-9", "workflow": "gds-job-v2"}
        assert beads_mod.default_board_answer(body) == beads_mod.NONE_WAIT
        assert body["beads"] is False
        assert await board.ensure_issue(
            _Sess(_sdef("job-abc", repo)), body=body, parent=None,
        ) is None
        assert br.calls == []

    asyncio.run(run())


def test_a_gds_job_session_starts_with_the_no_issue_answer(home, tmp_path, repo):
    """The same rule through the real route: the answer reaches the opening.

    The caller sends only the task and the workflow, which is what gds6's
    job-runner used to send before 0748d3ca -- and the opening that came back
    carried an issue it could not settle.
    """
    _register_py_harness()
    br = FakeBr()
    board = _board(br, repo)
    seen = {}

    from claude_launcher.daemon import onboard

    real = onboard.arrange

    async def spy(plan, **kw):
        seen[kw["name"]] = plan.task
        return await real(plan, **kw)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        onboard.arrange = spy
        try:
            resp = await client.post(
                "/api/sessions",
                json={"name": "job-a", "profile": "py", "cwd": str(repo),
                      "task": "extract this document", "workflow": "gds-job-v2"},
                headers=BEARER,
            )
            assert resp.status == 201, await resp.text()
            assert br.calls == []                       # nothing minted
            opening = seen["job-a"]
            assert opening.startswith("extract this document\n\nno issue:")
            assert "wait for instructions" in opening
            assert "keep its status current" not in opening
            await mgr.shutdown_all()
        finally:
            onboard.arrange = real
            await client.close()

    asyncio.run(run())


def test_each_no_issue_note_forbids_what_the_other_one_asks_for():
    """A block saying only "no issue was created" leaves the session free to
    decide that finding one is helpful, which is the behaviour this splits."""
    wait = beads_mod.compose_none_note(beads_mod.NONE_WAIT)
    auto = beads_mod.compose_none_note(beads_mod.NONE_AUTO, session="w1")
    assert wait.startswith("no issue:") and auto.startswith("no issue:")

    assert "wait for instructions" in wait
    assert "Do NOT search the board" in wait
    assert "wait for the user to type one" in wait

    assert "assign yourself" in auto
    assert "claunch beads update <id> --assignee w1" in auto
    assert "do NOT need anyone to confirm" in auto
    # and it does not turn "take one off the board" into "write a new one"
    assert "rather than minting an issue" in auto


def test_issue_text_writes_the_issue_and_the_task_is_left_alone(repo):
    """The whole point of the box: the board holds the specification and the
    terminal holds the first instruction, and they are no longer one text."""
    br = FakeBr()
    board = _board(br, repo)

    async def run():
        made = await board.ensure_issue(
            _Sess(_sdef("s3", repo)),
            body={
                "task": "read your issue and start",
                "issue_text": (
                    "Rail must answer the board" + chr(10) * 2
                    + "every row, one call"
                ),
            },
            parent=None,
        )
        issue = br.issues[made["issue"]]
        assert issue["title"] == "Rail must answer the board"
        assert "every row, one call" in issue["description"]
        # the task is NOT what was written down, and the record says so
        assert "read your issue and start" not in issue["description"]
        assert "issue text written when session s3 was created" in issue["description"]
        assert made["from_issue_text"] is True

    asyncio.run(run())


def test_issue_text_alone_still_mints(repo):
    """The guard used to read "no task, nothing to write down". With two
    boxes that is no longer the same sentence: a session created with only a
    specification must still get its issue."""
    br = FakeBr()
    board = _board(br, repo)

    async def run():
        made = await board.ensure_issue(
            _Sess(_sdef("s1", repo)), body={"issue_text": "the whole job"},
            parent=None,
        )
        assert made and made["created"] is True
        assert br.issues[made["issue"]]["title"] == "the whole job"

    asyncio.run(run())


def test_a_mint_in_a_registered_workspace_reaches_the_board(repo, home):
    """The regression the user reported as "issue text does not work".

    A session created in a registered workspace has its workspace recorded
    as YAML front matter, so its description opens with ``---`` -- and
    ``br`` read that as another option and refused the create at parse time.
    Nothing was written, the session started with no issue, and the only
    trace was a warning in the daemon log (63 of them between 2026-09-18 and
    2026-09-22). What the mint is asked for is both halves at once: the
    issue exists, and the session is its assignee.
    """
    from claude_launcher import workspaces

    workspaces.add(str(repo), "somewhere")
    br = FakeBr()
    board = _board(br, repo)

    async def run():
        made = await board.ensure_issue(
            _Sess(_sdef("s689", repo)),
            body={"task": "boot", "issue_text": "fix the rail"},
            parent="s469",
        )
        assert made and made["created"] is True
        issue = br.issues[made["issue"]]
        assert issue["assignee"] == "s689"
        assert beads_meta.workspace_of(issue) == "somewhere"
        assert issue["description"].startswith("---")
        assert "fix the rail" in beads_meta.parse(issue["description"])[1]
        # the description reached br as a VALUE, which is the whole fix
        (create,) = [c for c in br.calls if "create" in c]
        assert not any(arg == "--description" for arg in create)
        assert any(
            arg.startswith("--description=---") for arg in create
        ), create

    asyncio.run(run())


def test_an_empty_issue_text_changes_nothing(repo):
    """Every caller that predates the field, and every form left blank."""
    br = FakeBr()
    board = _board(br, repo)

    async def run():
        made = await board.ensure_issue(
            _Sess(_sdef("s1", repo)),
            body={"task": "mint from me", "issue_text": "   "}, parent=None,
        )
        issue = br.issues[made["issue"]]
        assert issue["title"] == "mint from me"
        assert "opening task of session s1" in issue["description"]
        assert made["from_issue_text"] is False

    asyncio.run(run())


def test_a_contradictory_board_answer_is_refused_rather_than_half_applied():
    """``issue_text`` says "write a new one" and each of the other three ways
    of answering says "do something else with the board". Sent together the
    adopt branch would win and the written text would vanish without a word,
    which is the failure this area exists to remove."""
    check = beads_mod.check_request
    assert check({"issue_text": "spec"}) is None          # alone: fine
    assert check({"issue": "x-1", "task": "go"}) is None  # without it: fine
    assert check({"issue_text": "  ", "issue": "x-1"}) is None  # blank is absent

    for body, expect in (
        ({"issue_text": "spec", "issue": "x-1"}, "x-1"),
        ({"issue_text": "spec", "beads": False}, "beads"),
        ({"issue_text": "spec", "beads": "none-auto"}, "beads"),
        ({"issue_text": "spec", "task": "do it" + chr(10) + "issue: x-9"}, "x-9"),
        ({"issue_text": "spec", "context": "issue: x-9"}, "x-9"),
    ):
        with pytest.raises(beads_mod.BoardRequestError) as exc:
            check(body)
        # both halves named, so the caller knows which one to drop
        assert "issue_text" in str(exc.value) and expect in str(exc.value)


def test_the_link_note_points_a_session_at_a_record_it_has_not_read():
    """An agent told "registered from this task" reasonably skips a record it
    believes it has already read — which is the half of its instructions it
    would then be missing."""
    plain = beads_mod.compose_link_note("x-1", mode=beads_mod.MINTED)
    assert "registered from this task" in plain
    written = beads_mod.compose_link_note("x-1", mode=beads_mod.MINTED, text=True)
    assert "registered from this task" not in written
    assert "says MORE than it does" in written
    assert "claunch beads show x-1" in written


def test_the_link_note_tells_a_joiner_it_is_not_the_assignee():
    minted = beads_mod.compose_link_note("x-1", mode=beads_mod.MINTED)
    assert "registered from this task" in minted and "claunch beads show x-1" in minted
    took = beads_mod.compose_link_note("x-1", mode=beads_mod.TAKE)
    assert "assigned to you" in took
    joined = beads_mod.compose_link_note(
        "x-1", mode=beads_mod.JOIN, held_by="s9", mesh="m1"
    )
    assert "JOINED" in joined and "NOT its assignee" in joined
    assert "claunch mesh send m1 s9" in joined
    # with no shared mesh the instruction cannot name one, and must not pretend
    alone = beads_mod.compose_link_note("x-1", mode=beads_mod.JOIN, held_by="s9")
    assert "mesh send" not in alone and "s9" in alone


def test_candidates_offer_active_issues_with_the_verdict_the_creation_path_will_take(repo):
    br = FakeBr()
    br.add(id="free", title="nobody's", status="open", priority=2)
    br.add(id="ready", title="triaged", status="in_ready", priority=1)
    br.add(id="held", title="the leader's", status="in_progress", assignee="lead")
    br.add(id="dead", title="orphaned", status="open", assignee="old")
    br.add(id="done", title="finished", status="closed")
    board = _board(br, repo)
    mgr = _Manager(
        lead=_Sess(_sdef("lead", repo), status="busy"),
        old=_Sess(_sdef("old", repo), status="exited", exit_code=0),
    )

    async def run():
        view = await board.candidates(str(repo), mgr)
        assert view["root"] == str(repo) and view["error"] is None
        by_id = {i["id"]: i for i in view["issues"]}
        assert "done" not in by_id  # closed issues are not on offer
        assert by_id["free"]["mode"] == beads_mod.TAKE
        assert by_id["ready"]["mode"] == beads_mod.TAKE
        assert by_id["held"]["mode"] == beads_mod.JOIN
        assert by_id["held"]["held_by"] == "lead"
        assert by_id["dead"]["mode"] == beads_mod.TAKE
        # in_progress ranks above in_ready and open, so the held one leads the list
        assert view["issues"][0]["id"] == "held"
        assert [i["id"] for i in view["issues"]].index("ready") < [
            i["id"] for i in view["issues"]
        ].index("free")

        bare = beads_mod.Board(br, root_for=lambda cwd: None)
        blind = await bare.candidates("nowhere")
        assert blind["issues"] == [] and "no board" in blind["error"]

    asyncio.run(run())


def test_no_task_means_no_issue_and_a_missing_board_is_never_an_error(repo, tmp_path):
    br = FakeBr()
    board = _board(br, repo)

    async def run():
        assert await board.ensure_issue(_Sess(_sdef("s1", repo)), body={}, parent=None) is None
        assert br.calls == []
        bare = beads_mod.Board(br, root_for=lambda cwd: None)
        assert await bare.ensure_issue(
            _Sess(_sdef("s1", tmp_path)), body={"task": "x"}, parent=None
        ) is None
        view = await bare.session_view(_Sess(_sdef("s1", tmp_path)))
        assert view["issues"] == [] and "no board" in view["error"]

    asyncio.run(run())


def test_the_setting_turns_creation_off(repo):
    br = FakeBr()
    board = _board(br, repo)
    store.update(lambda doc: doc.update({"daemon": {"beads_auto_issue": False}}))

    async def run():
        assert await board.ensure_issue(
            _Sess(_sdef("s1", repo)), body={"task": "x"}, parent=None
        ) is None
        assert br.calls == []

    asyncio.run(run())


def test_session_view_and_fleet_view_draw_the_same_match(repo):
    br = FakeBr()
    br.add(id="a", title="mine", assignee="s1", status="in_progress")
    br.add(id="b", title="theirs", assignee="s2")
    br.add(id="c", title="referenced", created_by="lead")
    board = _board(br, repo)

    async def run():
        s1 = _Sess(_sdef("s1", repo, issue="a", task="also issue: c"))
        s2 = _Sess(_sdef("s2", repo), status="busy")
        view = await board.session_view(s1)
        assert view["root"] == str(repo) and view["issue"] == "a"
        assert [(i["id"], i["via"]) for i in view["issues"]] == [
            ("a", ["link", "assignee"]), ("c", ["task"]),
        ]
        fleet = await board.fleet_view([s1, s2], extra_roots=[str(repo)])
        assert len(fleet["boards"]) == 1
        b = fleet["boards"][0]
        assert [s["name"] for s in b["sessions"]] == ["s1", "s2"]
        owners = {i["id"]: [(s["name"], s["status"]) for s in i["sessions"]] for i in b["issues"]}
        assert owners == {"a": [("s1", "idle")], "b": [("s2", "busy")], "c": [("s1", "idle")]}

    asyncio.run(run())


def test_issue_links_answer_the_work_links_alone(repo):
    """The timeline collector's read (claunch-0ephi.12): link, assignee and
    task count; ``created_by`` alone does not, exactly as in fleet_view."""
    br = FakeBr()
    br.add(id="a", title="mine", assignee="s1", status="in_progress")
    br.add(id="b", title="filed only", created_by="s1")
    br.add(id="c", title="assigned", assignee="s1")
    br.add(id="d", title="referenced")
    board = _board(br, repo)

    async def run():
        s1 = _Sess(_sdef("s1", repo, issue="a", task="see issue: d"))
        view = await board.issue_links([s1], extra_roots=[str(repo)])
        assert view["available"] is True
        # b is created_by s1 and nothing else -- a leader files dozens of
        # issues and works on few of them, so it is not a work link.
        assert view["links"] == {"a": ["s1"], "c": ["s1"], "d": ["s1"]}
        assert not [c for c in br.calls if "show" in c], "the links route reads no detail"

    asyncio.run(run())


def test_stream_view_does_not_rescan_the_page_per_session(repo, monkeypatch):
    """claunch-0ephi.9.1: ``stream_view`` used ``match()`` per session over
    the page's rows. The indexed match answers the same owners; if the route
    goes back to the scan, this raises."""
    br = FakeBr()
    br.add(id="a", assignee="s1")
    br.add(id="b")
    board = _board(br, repo)

    def boom(*_args, **_kwargs):
        raise AssertionError("stream_view still scans with match()")

    monkeypatch.setattr(beads_mod, "match", boom)

    async def run():
        s1 = _Sess(_sdef("s1", repo))
        view = await board.stream_view([s1], [str(repo)], limit=10)
        entry = view["boards"][0]
        owners = {i["id"]: [(s["name"], s["via"]) for s in i["sessions"]]
                  for i in entry["issues"]}
        assert owners == {"a": [("s1", ["assignee"])], "b": []}

    asyncio.run(run())


def test_stream_view_matches_off_the_event_loop(repo, monkeypatch):
    """The owners are built on a worker thread, not while the loop waits."""
    br = FakeBr()
    br.add(id="a", assignee="s1")
    board = _board(br, repo)
    seen = {}
    real = beads_mod._owned_of

    def watch(specs, index):
        seen["thread"] = threading.current_thread()
        return real(specs, index)

    monkeypatch.setattr(beads_mod, "_owned_of", watch)

    async def run():
        s1 = _Sess(_sdef("s1", repo))
        await board.stream_view([s1], [str(repo)], limit=10)
        assert seen["thread"] is not threading.main_thread()

    asyncio.run(run())


def test_issue_summaries_read_the_listing_once(repo):
    """The batch read (claunch-0ephi.12) projects the requested ids out of a
    single cached listing, carries ``parent`` for the caller's chain, and
    names what no board has."""
    br = FakeBr()
    br.add(id="a", title="A", status="in_progress", parent="epic", priority=1)
    br.add(id="epic", title="E")
    br.add(id="unasked")
    board = _board(br, repo)

    async def run():
        view = await board.issue_summaries([], [str(repo)], ["a", "epic", "nope"])
        assert [i["id"] for i in view["issues"]] == ["a", "epic"]
        assert view["missing"] == ["nope"] and view["unread"] == []
        a = view["issues"][0]
        assert set(a) == {"id", "title", "status", "parent", "priority",
                          "updated_at", "workspace"}
        assert a["parent"] == "epic" and a["title"] == "A"
        listing = [c for c in br.calls if "list" in c]
        assert len(listing) == 1, "one listing answers the whole batch"
        assert not [c for c in br.calls if "show" in c], "no per-issue fan-out"

    asyncio.run(run())


def _summary_boards(board, monkeypatch, boards, delay=0.0):
    """Stand ``board`` on several fake boards: ``boards`` is
    ``[(root name, issue prefix, [ids])]`` in fleet order. Returns the list
    of roots whose listing was read."""
    roots = [Path(f"/b/{name}") for name, _, _ in boards]
    spec = {str(r): (prefix, ids) for r, (_, prefix, ids) in zip(roots, boards)}
    reads = []

    async def group(_sessions, _extra=()):
        return {str(r): [] for r in roots}, list(roots)

    async def listing(root):
        reads.append(Path(root).name)
        await asyncio.sleep(delay)
        return [{"id": i, "title": i} for i in spec[str(root)][1]]

    monkeypatch.setattr(board, "_group_by_root", group)
    monkeypatch.setattr(board, "issues_or_stale", listing)
    monkeypatch.setattr(board, "board_head", lambda root: {
        "workspace": Path(root).name, "issue_prefix": spec[str(root)][0]})
    return reads


def test_issue_summaries_read_the_ids_own_board_first(repo, monkeypatch):
    """claunch-lrt95.1: boards were read one after another in fleet order, so
    a batch of claunch ids waited for the cold listings of every board before
    claunch's. The board whose prefix the ids carry is read first, and a board
    no id points at is not read once everything is found."""
    board = _board(FakeBr(), repo)
    reads = _summary_boards(board, monkeypatch, [
        ("gds5", "gds5", ["gds5-a"]),
        ("gds6", "gds6", ["gds6-a"]),
        ("claunch", "claunch", ["claunch-a", "claunch-b"]),
    ])

    async def run():
        view = await board.issue_summaries([], [], ["claunch-b", "claunch-a"])
        assert [i["id"] for i in view["issues"]] == ["claunch-b", "claunch-a"]
        assert view["issues"][0]["workspace"] == "claunch"
        assert view["missing"] == [] and view["unread"] == []
        assert reads == ["claunch"]

    asyncio.run(run())


def test_issue_summaries_read_the_other_boards_at_once(repo, monkeypatch):
    """An id no prefix claims (or one no board has) still sends the batch to
    every board -- ``missing`` means no board has it -- but those boards are
    read together, so the wait is the slowest listing and not their sum."""
    board = _board(FakeBr(), repo)
    reads = _summary_boards(board, monkeypatch, [
        ("gds5", "gds5", ["gds5-a"]),
        ("gds6", "gds6", ["gds6-a", "odd-1"]),
        ("claunch", "claunch", ["claunch-a"]),
        ("mux", "mux", []),
        ("ue", "ue", []),
    ], delay=0.3)

    async def run():
        start = time.monotonic()
        view = await board.issue_summaries(
            [], [], ["claunch-a", "odd-1", "nope-9"])
        took = time.monotonic() - start
        assert [i["id"] for i in view["issues"]] == ["claunch-a", "odd-1"]
        assert view["issues"][1]["workspace"] == "gds6"
        assert view["missing"] == ["nope-9"] and view["unread"] == []
        assert sorted(reads) == ["claunch", "gds5", "gds6", "mux", "ue"]
        # One after another: 5 x 0.3 = 1.5 s. Two waves: 0.6 s.
        assert took < 1.2, f"two waves of 0.3 s took {took:.2f} s"

    asyncio.run(run())


def test_issue_summaries_find_ids_no_prefix_names(repo, monkeypatch):
    """An id whose prefix names no board, and a board whose directory name is
    not its issue prefix: the first wave reads only the board the prefix
    does name, the rest are searched for what is left, and an id no board
    has comes back in ``missing``."""
    board = _board(FakeBr(), repo)
    reads = _summary_boards(board, monkeypatch, [
        ("inbox", "claunch", ["claunch-a"]),
        ("gds6", "gds6", ["legacy-7"]),
        ("mux", "mux", []),
    ])

    async def run():
        view = await board.issue_summaries(
            [], [], ["legacy-7", "claunch-a", "ghost-1"])
        assert [i["id"] for i in view["issues"]] == ["legacy-7", "claunch-a"]
        assert view["issues"][1]["workspace"] == "inbox"
        assert view["issues"][0]["workspace"] == "gds6"
        assert view["missing"] == ["ghost-1"] and view["unread"] == []
        assert reads[0] == "inbox"
        assert sorted(reads[1:]) == ["gds6", "mux"]

    asyncio.run(run())


def test_issue_summaries_keep_other_boards_when_one_fails_or_lags(repo, monkeypatch):
    """Read together, a board that cannot be listed costs only its own ids --
    they come back in ``unread``, not ``missing`` -- and a slow board delays
    the answer by its own listing, without dropping what the others found."""
    board = _board(FakeBr(), repo)
    reads = _summary_boards(board, monkeypatch, [
        ("gds5", "gds5", ["gds5-a"]),
        ("gds6", "gds6", ["gds6-a"]),
        ("slow", "slow", ["slow-a"]),
    ])
    listing = board.issues_or_stale

    async def flaky(root):
        name = Path(root).name
        if name == "gds5":
            reads.append(name)
            raise beads_mod.cli_beads.BeadsError("board locked")
        if name == "slow":
            await asyncio.sleep(0.4)
        return await listing(root)

    monkeypatch.setattr(board, "issues_or_stale", flaky)

    async def run():
        start = time.monotonic()
        view = await board.issue_summaries(
            [], [], ["gds6-a", "slow-a", "gds5-a", "other-1"])
        took = time.monotonic() - start
        assert [i["id"] for i in view["issues"]] == ["gds6-a", "slow-a"]
        assert view["unread"] == ["gds5-a", "other-1"]
        assert view["missing"] == []
        assert took < 0.75, f"one 0.4 s board took {took:.2f} s"

    asyncio.run(run())


def test_issue_routes_are_not_read_as_issue_ids(home, tmp_path, repo):
    """The two literal routes sit before ``/api/beads/{id}``: "issue-links"
    and "issues" are perfectly good issue ids to that pattern."""
    br = FakeBr()
    br.add(id="a", title="A", assignee="s1")
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            resp = await client.get(
                f"/api/beads/issue-links?cwd={repo}", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert "links" in doc and "issue" not in doc

            resp = await client.get(
                f"/api/beads/issues?cwd={repo}&ids=a,nope", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert [i["id"] for i in doc["issues"]] == ["a"]
            assert doc["missing"] == ["nope"]

            resp = await client.get(f"/api/beads/issues?cwd={repo}", headers=BEARER)
            assert resp.status == 400

            too_many = ",".join(f"i-{n}" for n in range(101))
            resp = await client.get(
                f"/api/beads/issues?cwd={repo}&ids={too_many}", headers=BEARER)
            assert resp.status == 400
        finally:
            await client.close()

    asyncio.run(run())


def test_the_fleet_listing_leaves_the_prose_to_the_detail_route(repo):
    """The board cards and rows draw id, title, status, priority, labels,
    assignee and the sessions -- never the description or the close reason.
    On this fleet's board those fields were 3.4 MB of a 10.2 MB answer,
    serialized on every poll for a page that never rendered them
    (claunch-1a0ok). The detail pane and the rail's hover card read other
    answers, so the listing drops them and the cache keeps them whole."""
    br = FakeBr()
    long_text = "x" * (beads_mod.PREVIEW_CHARS + 200)
    br.add(id="a", title="mine", description=long_text, assignee="s1")
    br.add(id="b", title="done", close_reason="landed as 1234", status="closed")
    board = _board(br, repo)

    async def run():
        view = await board.fleet_view([], extra_roots=[str(repo)])
        rows = {i["id"]: i for i in view["boards"][0]["issues"]}
        for row in rows.values():
            assert "description" not in row
            assert "description_full" not in row
            assert "close_reason" not in row
        # What the cards do draw survives the projection.
        assert rows["a"]["title"] == "mine" and rows["a"]["assignee"] == "s1"
        # The cached listing the daemon's own lifecycle reads keeps the text.
        cached = {r["id"]: r for r in await board.issues(repo)}
        assert cached["a"]["description"] == long_text

    asyncio.run(run())


def test_the_detail_route_carries_the_description_the_listing_drops(
        home, tmp_path, repo):
    """The fleet listing no longer carries the prose, so the detail pane has
    to be the one route that does -- a listing that dropped it and a detail
    route that dropped it too would empty the Description section."""
    br = FakeBr()
    br.add(id="a", title="mine", description="the whole story",
           close_reason="landed as 1234", status="closed")
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200,
                             restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            resp = await client.get("/api/beads", headers=BEARER)
            fleet = await resp.json()
            row = fleet["boards"][0]["issues"][0]
            assert "description" not in row and "close_reason" not in row
            resp = await client.get(f"/api/beads/a?cwd={repo}", headers=BEARER)
            detail = await resp.json()
            assert detail["issue"]["description"] == "the whole story"
            assert detail["issue"]["close_reason"] == "landed as 1234"
        finally:
            await client.close()

    asyncio.run(run())


def test_the_fleet_view_matches_through_its_index(repo, monkeypatch):
    """The per-session :func:`match` scan is gone from the fleet view.

    ``match`` walks every issue for every session -- 7,400 × 949 on the live
    daemon (claunch-0ephi.9). Patched to raise, it proves the view answers
    from the board's index instead: a revert to the old loop fails here
    rather than just getting slow again.
    """
    br = FakeBr()
    br.add(id="a", title="mine", assignee="s1", status="in_progress")
    br.add(id="b", title="theirs", assignee="s2")
    br.add(id="c", title="referenced", created_by="lead")
    br.add(id="d", title="made by me", created_by="s1")
    board = _board(br, repo)

    def no_scan(*_args, **_kwargs):
        raise AssertionError("fleet_view fell back to the per-session match scan")

    monkeypatch.setattr(beads_mod, "match", no_scan)

    async def run():
        s1 = _Sess(_sdef("s1", repo, issue="a", task="also issue: c"))
        s2 = _Sess(_sdef("s2", repo), status="busy")
        fleet = await board.fleet_view([s1, s2], extra_roots=[str(repo)])
        owners = {i["id"]: [(o["name"], o["via"], o["status"]) for o in i["sessions"]]
                  for i in fleet["boards"][0]["issues"]}
        assert owners == {
            "a": [("s1", ["link", "assignee"], "idle")],
            "b": [("s2", ["assignee"], "busy")],
            "c": [("s1", ["task"], "idle")],
            "d": [("s1", ["created_by"], "idle")],
        }

    asyncio.run(run())


def test_the_index_answers_what_match_answers():
    """Same ``via`` lists, same rows: the index is a re-reading, not a rule
    change. A row that answers to two of a session's keys is listed once."""
    rows = [
        {"id": "a", "status": "open", "assignee": "s1", "created_by": "s1"},
        {"id": "b", "status": "in_progress", "assignee": "s2"},
        {"id": "c", "status": "closed", "created_by": "lead"},
        {"id": "d", "status": "open", "assignee": "s1", "updated_at": "2026-01-01T00:00:00Z"},
        {"id": "e", "status": "open"},
    ]
    index = beads_mod.MatchIndex(rows)
    for name, issue, task in [
        ("s1", "a", "issue: c, issue: e"),
        ("s1", None, ""),
        ("s2", "a", "issue: a"),
        ("nobody", None, "no reference"),
    ]:
        want = [(m["id"], m["via"]) for m in beads_mod.match(
            rows, name, issue=issue, task=task)]
        got = index.owned(name, issue=issue, task=task)
        assert dict(got) == dict(want)
        assert len(got) == len(want)


def test_the_fleet_view_composes_off_the_event_loop(repo, monkeypatch):
    """The match runs in a worker thread: on the loop it was a 9.5 s stall
    (claunch-0ephi.9), and the daemon runs a free-threading build, so moving
    it is a real gain rather than a GIL hand-off."""
    br = FakeBr()
    br.add(id="a", title="mine", assignee="s1")
    board = _board(br, repo)
    seen = {}
    original = beads_mod._owned_of

    def spy(specs, index):
        seen["thread"] = threading.get_ident()
        return original(specs, index)

    monkeypatch.setattr(beads_mod, "_owned_of", spy)

    async def run():
        main = threading.get_ident()
        await board.fleet_view([_Sess(_sdef("s1", repo))], extra_roots=[str(repo)])
        return main

    main = asyncio.run(run())
    assert seen["thread"] != main


def test_the_fleet_view_reads_its_boards_together(tmp_path, monkeypatch):
    """The boards are asked at the same time, so the page pays the slowest
    board instead of their sum.

    Awaited one at a time, five boards measured 37.9 s cold on the live daemon
    (2026-11-30, claunch-igq4t) and the Beads tab stayed blank. The check is
    overlap, not wall clock: a sequential loop never has two reads in flight,
    however slow or fast the machine is. The board reads themselves are stood
    in for, so this measures the fleet view's scheduling alone.
    """
    roots = []
    for n in range(3):
        d = tmp_path / f"board{n}"
        d.mkdir()
        roots.append(d)
    inflight = {"now": 0, "most": 0}

    async def no_br(argv, cwd):
        raise AssertionError("this test stubs the board reads")

    board = beads_mod.Board(
        no_br, root_for=lambda cwd: Path(cwd) if cwd else None)
    monkeypatch.setattr(board, "available", lambda: True)
    monkeypatch.setattr(board, "has_board", lambda root, doc: True)

    async def slow_issues(root):
        inflight["now"] += 1
        inflight["most"] = max(inflight["most"], inflight["now"])
        try:
            await asyncio.sleep(0.05)
            return []
        finally:
            inflight["now"] -= 1

    async def no_edges(root, rows, **kw):
        return []

    monkeypatch.setattr(board, "issues", slow_issues)
    monkeypatch.setattr(board, "edges", no_edges)

    async def run():
        return await board.fleet_view([], extra_roots=[str(r) for r in roots])

    view = asyncio.run(run())
    assert inflight["most"] >= 2
    # The answer keeps ``order``'s order, so asking together does not move the
    # boards the page draws.
    assert [b["root"] for b in view["boards"]] == [str(r) for r in roots]


def test_the_fleet_view_answers_from_a_listing_it_already_holds(tmp_path, monkeypatch):
    """A board listing is seconds; the page must not pay for one it has.

    ``issues`` expires after :data:`beads_mod.CACHE_TTL` (2 s), and the queue
    builder refreshes these same boards every cycle, so the listing the
    daemon holds is normally a few seconds old and good enough to draw. The
    fleet view reads through ``issues_or_stale``, which answers at once and
    warms the next one behind the answer (claunch-igq4t). Waiting for a
    fresh listing here measured 97-111 s for the five boards on a loaded
    daemon.
    """
    d = tmp_path / "board0"
    d.mkdir()

    async def no_br(argv, cwd):
        raise AssertionError("a stale answer must not fork br")

    board = beads_mod.Board(no_br, root_for=lambda cwd: Path(cwd) if cwd else None)
    monkeypatch.setattr(board, "available", lambda: True)
    monkeypatch.setattr(board, "has_board", lambda root, doc: True)
    rows = [{"id": "claunch-1", "title": "a listing this daemon holds"}]
    # Past CACHE_TTL, inside STALE_TTL: a stale answer, not a missing one.
    board._cache[str(d)] = (board._clock() - (beads_mod.CACHE_TTL + 5.0), rows)

    async def slow_issues(root):
        await asyncio.sleep(10)
        return rows

    async def no_edges(root, rows_, **kw):
        return []

    monkeypatch.setattr(board, "issues", slow_issues)
    monkeypatch.setattr(board, "edges", no_edges)

    started = time.monotonic()
    view = asyncio.run(board.fleet_view([], extra_roots=[str(d)]))
    elapsed = time.monotonic() - started

    entry = view["boards"][0]
    assert entry["error"] is None
    assert [row["id"] for row in entry["issues"]] == ["claunch-1"]
    assert elapsed < 2.0, f"the fleet view waited {elapsed:.1f}s for a listing"


def test_a_listing_sized_answer_is_parsed_off_the_event_loop(repo, monkeypatch):
    """A board listing is ~10 MB of JSON; parsing it on the loop was 0.4-1.1 s
    behind every poll (claunch-igq4t). A small answer keeps the inline parse,
    where the thread hop would cost more than the parse itself."""
    big = json.dumps({"issues": [
        {"id": "a", "title": "x" * (beads_mod.PARSE_OFF_LOOP_BYTES + 16)}]})
    threads = {}

    async def br(argv, cwd):
        return 0, big, ""

    async def small(argv, cwd):
        return 0, '{"ok": true}', ""

    original = beads_mod._parse_first_json

    def spy(text):
        threads.setdefault("ids", []).append(threading.get_ident())
        return original(text)

    monkeypatch.setattr(beads_mod, "_parse_first_json", spy)

    async def run():
        threads["main"] = threading.get_ident()
        await beads_mod.Board(br, root_for=lambda cwd: repo).br(repo, ["list"])
        await beads_mod.Board(small, root_for=lambda cwd: repo).br(repo, ["list"])

    asyncio.run(run())
    assert threads["ids"][0] != threads["main"]
    # The small answer never reaches the helper: it is parsed inline.
    assert len(threads["ids"]) == 1


def test_listings_are_cached_briefly_and_writes_invalidate(repo):
    br = FakeBr()
    now = [100.0]
    board = beads_mod.Board(br, root_for=lambda cwd: repo, clock=lambda: now[0])

    async def run():
        await board.issues(repo)
        await board.issues(repo)
        assert sum(1 for c in br.calls if "list" in c) == 1
        now[0] += beads_mod.CACHE_TTL + 0.1
        await board.issues(repo)
        assert sum(1 for c in br.calls if "list" in c) == 2
        await board.br(repo, ["create", "x"], actor="s1")
        await board.issues(repo)
        assert sum(1 for c in br.calls if "list" in c) == 3

    asyncio.run(run())


def test_concurrent_listings_share_one_fork(repo):
    """N callers past the cache share ONE ``br list``, not N.

    The dashboard polls on a 2s clock and :data:`CACHE_TTL` is also 2s, so
    every poll lands just past an expiry. Measured on a live board: 20
    identical ``bd list --all --limit 0`` processes at once, all children of
    the daemon, with a single ``beads show`` answering in 78s. The cache
    alone does not prevent that -- it is empty exactly when the polls
    arrive.
    """
    br = FakeBr()
    br.add(id="a")
    now = [100.0]
    board = beads_mod.Board(br, root_for=lambda cwd: repo, clock=lambda: now[0])

    async def run():
        gate = asyncio.Event()
        inner = board.br
        started = []

        async def held(root, args, **kw):
            started.append(args)
            await gate.wait()
            return await inner(root, args, **kw)

        board.br = held
        callers = [asyncio.ensure_future(board.issues(repo)) for _ in range(8)]
        # The leader takes the board's store stamp on a worker thread before
        # it forks (claunch-lrt95.7), so wait for its fork rather than for a
        # fixed number of loop turns; then give the others the same turns.
        for _ in range(500):
            if started:
                break
            await asyncio.sleep(0.01)
        for _ in range(6):
            await asyncio.sleep(0)
        leader_forks = len(started)
        gate.set()
        results = await asyncio.gather(*callers)
        assert leader_forks == 1, (
            f"{leader_forks} forks started before the first finished -- the "
            f"callers did not share one read")
        assert all(r == results[0] for r in results)
        assert len(started) == 1

    asyncio.run(run())


@pytest.fixture
def shared_repo(tmp_path, monkeypatch):
    """A board on the machine's shared Dolt server, with that server's data
    directory under ``tmp_path``: ``(root, journal file)``.

    The layout is what bd 1.3.4 leaves (measured on this machine): the board's
    ``.beads`` holds only the mode files, and the data lives at
    ``<shared dir>/dolt/<dolt_database>/.dolt/noms``.
    """
    from claude_launcher import beads_service

    root = tmp_path / "repo"
    beads_dir = root / ".beads"
    beads_dir.mkdir(parents=True)
    (beads_dir / "metadata.json").write_text(json.dumps(
        {"database": "dolt", "backend": "dolt", "dolt_mode": "server",
         "dolt_database": "tb"}), encoding="utf-8")
    (beads_dir / "config.yaml").write_text(
        "dolt:\n  shared-server: true\n", encoding="utf-8")
    shared = tmp_path / "shared-server"
    noms = shared / "dolt" / "tb" / ".dolt" / "noms"
    noms.mkdir(parents=True)
    (noms / "manifest").write_bytes(b"m")
    journal = noms / ("v" * 32)
    journal.write_bytes(b"j")
    monkeypatch.setattr(beads_service, "shared_dir", lambda: shared)
    return root, journal


def _listings(br: FakeBr) -> int:
    return sum(1 for argv in br.calls if "list" in argv and "--all" in argv)


def _write_to_store(journal: Path) -> None:
    """What a write does to the shared server's files: the journal moves
    (measured: ``update``, ``comments add`` on the live board)."""
    st = journal.stat()
    with journal.open("ab") as fh:
        fh.write(b"w")
    os.utime(journal, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))


def test_an_unchanged_shared_board_is_listed_once_past_the_ttl(shared_repo):
    """A board whose stored data has not changed is not listed again.

    Measured on the live daemon (claunch-lrt95.7): 20 ``bd list --all``
    forks and 14.6 s of CPU per 30 s across six boards, because the listing
    was kept for CACHE_TTL (2 s) whatever had happened to the board. Past the
    TTL the daemon now compares the board's store stamp and keeps the rows.
    """
    root, _journal = shared_repo
    br = FakeBr()
    br.add(id="a")
    now = [100.0]
    board = beads_mod.Board(br, root_for=lambda cwd: root, clock=lambda: now[0])

    async def run():
        first = await board.issues(root)
        for _ in range(5):
            now[0] += beads_mod.CACHE_TTL + 1.0
            assert await board.issues(root) == first
        return first

    rows = asyncio.run(run())
    assert [r["id"] for r in rows] == ["a"]
    assert _listings(br) == 1


def test_a_write_to_the_store_lists_the_board_again(shared_repo):
    """A write made outside the daemon (another session's ``claunch beads``)
    moves the store stamp, and the next read past the TTL forks again."""
    root, journal = shared_repo
    br = FakeBr()
    br.add(id="a")
    now = [100.0]
    board = beads_mod.Board(br, root_for=lambda cwd: root, clock=lambda: now[0])

    async def run():
        await board.issues(root)
        br.add(id="b")
        _write_to_store(journal)
        now[0] += beads_mod.CACHE_TTL + 1.0
        return await board.issues(root)

    rows = asyncio.run(run())
    assert sorted(r["id"] for r in rows) == ["a", "b"]
    assert _listings(br) == 2


def test_the_daemons_own_write_drops_the_listing_whatever_the_stamp(shared_repo):
    """A write through this daemon invalidates at once: the stamp may not have
    moved yet (same mtime tick), and the Beads tab must not answer a drag from
    before itself."""
    root, _journal = shared_repo
    br = FakeBr()
    br.add(id="a")
    now = [100.0]
    board = beads_mod.Board(br, root_for=lambda cwd: root, clock=lambda: now[0])

    async def run():
        await board.issues(root)
        await board.br(root, ["update", "a", "--status", "in_progress"])
        return await board.issues(root)

    rows = asyncio.run(run())
    assert rows[0]["status"] == "in_progress"
    assert _listings(br) == 2


def test_a_stamp_older_than_the_cap_lists_the_board_again(shared_repo):
    """An unchanged stamp keeps a listing for MARKER_MAX_AGE at most, so a
    write the stamp could not see is not hidden for good."""
    root, _journal = shared_repo
    br = FakeBr()
    br.add(id="a")
    now = [100.0]
    board = beads_mod.Board(br, root_for=lambda cwd: root, clock=lambda: now[0])

    async def run():
        await board.issues(root)
        now[0] += beads_mod.MARKER_MAX_AGE + 1.0
        await board.issues(root)

    asyncio.run(run())
    assert _listings(br) == 2


def test_a_board_without_a_stamp_keeps_the_plain_ttl(repo):
    """An embedded board has no stamp -- its own reads rewrite its ``noms``
    files (measured on bd 1.3.4) -- so it is listed again past CACHE_TTL as
    before."""
    br = FakeBr()
    br.add(id="a")
    now = [100.0]
    board = beads_mod.Board(br, root_for=lambda cwd: repo, clock=lambda: now[0])

    async def run():
        await board.issues(repo)
        now[0] += beads_mod.CACHE_TTL + 1.0
        await board.issues(repo)

    asyncio.run(run())
    assert _listings(br) == 2


def test_store_marker_reads_the_shared_servers_files_only(shared_repo, tmp_path):
    """The stamp is the shared server's ``noms`` files; an embedded board and
    a board whose database name would leave that directory have none."""
    root, journal = shared_repo
    ref = beads_db.plain_ref(root)
    first = beads_mod.store_marker(ref)
    assert first is not None
    assert beads_mod.store_marker(ref) == first
    _write_to_store(journal)
    assert beads_mod.store_marker(ref) != first
    embedded = tmp_path / "embedded"
    (embedded / ".beads").mkdir(parents=True)
    (embedded / ".beads" / "beads.db").write_bytes(b"")
    assert beads_mod.store_marker(beads_db.plain_ref(embedded)) is None
    meta = root / ".beads" / "metadata.json"
    doc = json.loads(meta.read_text(encoding="utf-8"))
    doc["dolt_database"] = "../tb"
    meta.write_text(json.dumps(doc), encoding="utf-8")
    assert beads_mod.store_marker(ref) is None


def test_a_failed_shared_read_does_not_fail_every_waiter(repo):
    """One caller's failure must not become everyone's.

    A waiter is resolved with ``None`` rather than the exception, so it
    tries its own read. Otherwise a transient board error would fail every
    tab at once and none of them would retry.
    """
    br = FakeBr()
    br.add(id="a")
    now = [100.0]
    board = beads_mod.Board(br, root_for=lambda cwd: repo, clock=lambda: now[0])

    async def run():
        gate = asyncio.Event()
        inner = board.br
        calls = []

        async def flaky(root, args, **kw):
            calls.append(args)
            await gate.wait()
            if len(calls) == 1:
                raise RuntimeError("board fell over")
            return await inner(root, args, **kw)

        board.br = flaky
        first = asyncio.ensure_future(board.issues(repo))
        for _ in range(4):
            await asyncio.sleep(0)
        second = asyncio.ensure_future(board.issues(repo))
        for _ in range(4):
            await asyncio.sleep(0)
        gate.set()
        outcomes = await asyncio.gather(first, second, return_exceptions=True)
        assert isinstance(outcomes[0], RuntimeError), outcomes[0]
        rows = outcomes[1]
        assert not isinstance(rows, BaseException), rows
        assert [r["id"] for r in rows] == ["a"]

    asyncio.run(run())


def test_edges_are_read_only_where_the_listing_says_there_are_any(repo):
    """``br`` has no bulk edge dump, so the listing's counts are what keeps the
    read bounded: an issue with no outgoing edge is never asked about."""
    br = FakeBr()
    br.add(id="epic")
    br.add(id="kid")
    br.add(id="lone")
    br.link("kid", "epic")
    board = _board(br, repo)

    async def run():
        rows = await board.issues(repo)
        edges = await board.edges(repo, rows)
        # child first: `br dep add <child> <parent>` stores the edge on the
        # depending side, which is the child.
        assert edges == [{"from": "kid", "to": "epic", "type": "parent-child"}]
        asked = [c[c.index("list") + 1] for c in br.calls if "dep" in c]
        assert asked == ["kid"], asked
        # `epic` has a dependent, not a dependency -- asking it too would see
        # the one edge twice.
        assert "epic" not in asked and "lone" not in asked

    asyncio.run(run())


def test_the_listing_rows_answer_the_edges_without_asking_the_board(repo):
    """A bd listing carries each row's own edges (claunch-pnu1o), so a poll
    that already paid for the listing pays nothing for the graph: no ``dep
    list`` fork, no bulk request. The three paths are ordered rows -> bulk ->
    fan-out, and this pins the first one answering alone."""
    br = FakeBr()
    br.row_edges = True
    br.add(id="epic")
    br.add(id="kid")
    br.add(id="lone")
    br.link("kid", "epic")
    board = _board(br, repo)
    bulk_asked: list = []

    def bulk(root, name):
        bulk_asked.append(name)
        return None

    board._local_bulk_read = bulk

    async def run():
        rows = await board.issues(repo)
        edges = await board.edges(repo, rows)
        # Direction and shape survive the listing: child first, same as the
        # fan-out answers.
        assert edges == [{"from": "kid", "to": "epic", "type": "parent-child"}]
        assert [c for c in br.calls if "dep" in c] == []
        assert bulk_asked == []

    asyncio.run(run())


def test_the_edges_the_listing_carries_keep_their_type(repo):
    """The row's ``dependencies`` is asked for its stored edge, not just its
    ends: a child with a ``parent-child`` and a ``blocks`` edge keeps both
    kinds, and neither is folded into the other."""
    br = FakeBr()
    br.row_edges = True
    br.add(id="epic")
    br.add(id="other")
    br.add(id="kid")
    br.link("kid", "epic")                    # parent-child
    br.link("kid", "other", kind="blocks")
    board = _board(br, repo)

    async def run():
        rows = await board.issues(repo)
        edges = await board.edges(repo, rows)
        assert sorted((e["to"], e["type"]) for e in edges) == [
            ("epic", "parent-child"), ("other", "blocks")]
        assert [c for c in br.calls if "dep" in c] == []

    asyncio.run(run())


def test_a_cut_listing_hands_the_read_back_to_the_board(repo, caplog):
    """A row whose ``dependencies`` list is shorter than its own
    ``dependency_count`` is what a windowed or truncated listing looks like.
    Such rows are not trusted: the read falls back to the older paths, and
    the fallback is logged so a board that keeps cutting its listing is
    visible instead of quietly drawing a partial graph."""
    br = FakeBr()
    br.row_edges = True
    br.add(id="epic")
    br.add(id="kid")
    br.link("kid", "epic")
    br.issues["kid"]["dependencies"] = []     # the listing cut the edge out
    br.issues["kid"]["dependency_count"] = 3  # while the count says there are some
    board = _board(br, repo)

    async def run():
        rows = await board.issues(repo)
        with caplog.at_level(logging.INFO, logger=beads_mod.log.name):
            edges = await board.edges(repo, rows)
        assert edges == [{"from": "kid", "to": "epic", "type": "parent-child"}]
        assert [c[c.index("list") + 1] for c in br.calls if "dep" in c] == ["kid"]
        assert any("asking the board for them" in r.getMessage()
                   for r in caplog.records), [r.getMessage() for r in caplog.records]

    asyncio.run(run())


def test_a_row_whose_edge_key_is_missing_hands_the_read_back(repo, caplog):
    """A row that reports a count but carries no ``dependencies`` key is the
    same untrustworthy listing as a cut one, and the count is what says so.
    Another row carrying its list must not hide it: that used to keep the
    function on the listing path, so the keyless row's edges were dropped
    without a fallback and without a word (claunch-pnu1o.1)."""
    br = FakeBr()
    br.row_edges = True
    br.add(id="epic")
    br.add(id="kid")
    br.add(id="other")
    br.link("kid", "epic")
    br.link("other", "epic")
    br.issues["other"].pop("dependencies")     # the listing left the key off
    board = _board(br, repo)

    async def run():
        rows = await board.issues(repo)
        with caplog.at_level(logging.INFO, logger=beads_mod.log.name):
            edges = await board.edges(repo, rows)
        assert sorted((e["from"], e["to"]) for e in edges) == [
            ("kid", "epic"), ("other", "epic")]
        asked = [c[c.index("list") + 1] for c in br.calls if "dep" in c]
        # The fan-out's order follows the listing's rows, which nothing here
        # fixes -- only that both rows are asked is this change's business.
        assert sorted(asked) == ["kid", "other"], asked
        assert any("has no edges for other" in r.getMessage()
                   for r in caplog.records), [r.getMessage() for r in caplog.records]

    asyncio.run(run())


def test_reading_the_edges_does_not_throw_away_the_listing_it_came_from(repo):
    """``dep list`` is a read. It shares the ``dep`` verb with ``dep add``,
    which is a write -- so a rule written on the verb alone would have the
    dashboard's own poll invalidating the listing it had just paid for."""
    br = FakeBr()
    br.add(id="epic")
    br.add(id="kid")
    br.link("kid", "epic")
    board = _board(br, repo)

    async def run():
        rows = await board.issues(repo)
        await board.edges(repo, rows)
        await board.issues(repo)
        assert sum(1 for c in br.calls if "list" in c and "dep" not in c) == 1
        # ... and a real write still does invalidate both.
        await board.br(repo, ["dep", "add", "kid", "epic"], actor="s1")
        rows = await board.issues(repo)
        assert sum(1 for c in br.calls if "list" in c and "dep" not in c) == 2

    asyncio.run(run())


def test_edges_are_read_in_parallel(repo):
    """Each ``br dep list`` is its own subprocess, so a wide board's edge
    scan forks concurrently under a bounded fan-out instead of paying one
    ``br`` startup after another: the in-flight count passes 1 while every
    edge and its order survive."""
    br = FakeBr()
    br.add(id="epic")
    for n in range(6):
        br.add(id=f"kid-{n}")
        br.link(f"kid-{n}", "epic")
    state = {"inflight": 0, "max": 0}

    async def gated(argv, cwd):
        if "dep" in argv and "list" in argv:
            state["inflight"] += 1
            state["max"] = max(state["max"], state["inflight"])
            try:
                await asyncio.sleep(0.02)
            finally:
                state["inflight"] -= 1
        return await br(argv, cwd)

    board = beads_mod.Board(gated, root_for=lambda cwd: repo if cwd else None)

    async def run():
        rows = await board.issues(repo)
        edges = await board.edges(repo, rows)
        assert state["max"] > 1, "dep reads ran one at a time"
        # gather keeps the listing's order: one entry per child, in order.
        assert [(e["from"], e["to"]) for e in edges] == [
            (f"kid-{n}", "epic") for n in range(6)
        ]

    asyncio.run(run())


def test_reads_of_an_existing_board_run_without_the_board_lock(repo):
    """The board lock exists for creation and rebuild, not reads: a read
    against a board whose database already exists answers even while the
    lock is held, and a write still queues behind it."""
    br = FakeBr()
    br.add(id="a")
    board = _board(br, repo)

    async def run():
        lock = board._locks.setdefault(str(repo), threading.Lock())
        lock.acquire()
        rows = await asyncio.wait_for(board.issues(repo), timeout=1)
        assert [r["id"] for r in rows] == ["a"]
        # The write queues behind this held lock. It is SHIELDED from the
        # timeout on purpose: a cancelled waiter cannot give the lock back
        # until the acquire it is queued in finishes, and only this
        # `release()` lets that happen -- awaiting a cancelled waiter while
        # still holding the lock is a deadlock (measured: this exact
        # ordering hung the module). Cancellation of a board-lock waiter is
        # `test_a_cancelled_board_lock_waiter_does_not_keep_the_lock`'s
        # subject, not this one's.
        try:
            waiter = asyncio.ensure_future(
                board.br(repo, ["create", "b"], actor="s1"))
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(waiter), timeout=0.2)
        finally:
            lock.release()
        await asyncio.wait_for(waiter, 10.0)
        assert sum(1 for c in br.calls if "create" in c) == 1
        assert any(i["title"] == "b" for i in br.issues.values())

    asyncio.run(run())


def test_edge_cache_outlives_the_listing_ttl_but_dies_on_write(repo):
    """Edges cost one fork per issue with dependencies, so they keep a
    longer TTL than the listing: a re-read past CACHE_TTL is still
    answered from the cache, and a write through the daemon still drops
    it -- the page never draws a hierarchy from before its own edit."""
    br = FakeBr()
    br.add(id="epic")
    br.add(id="kid")
    br.link("kid", "epic")
    now = [1000.0]
    board = beads_mod.Board(
        br, root_for=lambda cwd: repo if cwd else None, clock=lambda: now[0]
    )

    async def dep_calls():
        return sum(1 for c in br.calls if "dep" in c and "list" in c)

    async def run():
        rows = await board.issues(repo)
        await board.edges(repo, rows)
        assert await dep_calls() == 1
        now[0] += beads_mod.CACHE_TTL + 1  # past the listing TTL, ...
        rows = await board.issues(repo)
        await board.edges(repo, rows)
        assert await dep_calls() == 1  # ... the edges are still cached
        await board.br(repo, ["dep", "add", "kid", "epic"], actor="s1")
        rows = await board.issues(repo)
        await board.edges(repo, rows)
        assert await dep_calls() == 2  # a write drops them

    asyncio.run(run())


def test_an_edge_read_that_fails_leaves_the_board_readable(repo):
    """A hierarchy is an ornament over a listing that is already useful. One
    unreadable issue must not cost the reader the whole board."""
    br = FakeBr()
    br.add(id="kid")
    br.add(id="epic")
    br.link("kid", "epic")

    async def broken(argv, cwd):
        if "dep" in argv:
            return 1, "", "br dep list exploded"
        return await br(argv, cwd)

    board = beads_mod.Board(broken, root_for=lambda cwd: repo)

    async def run():
        rows = await board.issues(repo)
        assert await board.edges(repo, rows) == []
        view = await board.fleet_view([], extra_roots=[str(repo)])
        board_entry = next(b for b in view["boards"] if b["root"] == str(repo))
        assert board_entry["deps"] == []
        assert {i["id"] for i in board_entry["issues"]} == {"kid", "epic"}

    asyncio.run(run())


def test_the_fleet_view_carries_the_edges_beside_the_issues(repo):
    br = FakeBr()
    br.add(id="epic")
    br.add(id="kid")
    br.link("kid", "epic")
    br.link("kid", "epic", kind="blocks")   # a second edge on the same issue
    board = _board(br, repo)

    async def run():
        view = await board.fleet_view([], extra_roots=[str(repo)])
        entry = next(b for b in view["boards"] if b["root"] == str(repo))
        assert entry["deps"] == [
            {"from": "kid", "to": "epic", "type": "parent-child"},
            {"from": "kid", "to": "epic", "type": "blocks"},
        ]
        # one `dep list` for the one issue that has any, however many it has
        assert sum(1 for c in br.calls if "dep" in c) == 1

    asyncio.run(run())


def test_stream_view_reads_a_bounded_priority_page(repo):
    """The incremental board endpoint asks ``br`` for one extra row, so it
    can return a continuation marker without serializing the whole board."""
    br = FakeBr()
    for n in range(5):
        br.add(id=f"p1-{n}", priority=1, title=f"P1 {n}")
    br.add(id="p2", priority=2, title="P2")
    board = _board(br, repo)

    async def run():
        view = await board.stream_view([], extra_roots=[str(repo)], limit=2, priority=1)
        entry = view["boards"][0]
        assert [i["id"] for i in entry["issues"]] == ["p1-0", "p1-1"]
        assert entry["has_more"] is True
        assert view["has_more"] is True and view["next_offset"] == 2
        listing = next(c for c in br.calls if "list" in c)
        assert "--limit" in listing and listing[listing.index("--limit") + 1] == "3"
        assert "--priority" in listing and listing[listing.index("--priority") + 1] == "1"

        tail = await board.stream_view(
            [], extra_roots=[str(repo)], offset=4, limit=2, priority=1,
        )
        assert [i["id"] for i in tail["boards"][0]["issues"]] == ["p1-4"]
        assert tail["has_more"] is False and tail["next_offset"] is None

    asyncio.run(run())


@pytest.mark.parametrize("field", ["updated_at", "created_at", "priority", "title"])
def test_stream_sort_direction_and_cache_are_separate(repo, field):
    br = FakeBr()
    br.add(id="a")
    board = _board(br, repo)

    async def run():
        for direction in ("asc", "desc"):
            await board.stream_view([], [str(repo)], sort=field, direction=direction)
            listing = [c for c in br.calls if "list" in c][-1]
            # the page API names sorts ``updated_at``/``created_at``; bd
            # spells them ``updated``/``created`` (PAGE_SORT_ALIASES).
            assert listing[listing.index("--sort") + 1] == {
                "updated_at": "updated", "created_at": "created"}.get(field, field)
            assert ("--reverse" in listing) == (
                (direction == "asc") == (field in {"created_at", "updated_at"})
            )
        assert len([c for c in br.calls if "list" in c]) == 2
        await board.stream_view([], [str(repo)], sort=field, direction="asc")
        assert len([c for c in br.calls if "list" in c]) == 2
        assert len(board._page_cache) == 2
        assert len(board._page_deps) == 2

    asyncio.run(run())


def test_stream_route_validates_and_returns_the_continuation(home, tmp_path, repo):
    br = FakeBr()
    br.add(id="a", priority=1)
    br.add(id="b", priority=1)
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            resp = await client.get(
                f"/api/beads/stream?cwd={repo}&limit=1&priority=1", headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 200, doc
            entry = next(b for b in doc["boards"] if b["root"] == str(repo))
            assert [i["id"] for i in entry["issues"]] == ["a"]
            assert doc["has_more"] is True and doc["next_offset"] == 1
            bad = await client.get("/api/beads/stream?limit=zero", headers=BEARER)
            assert bad.status == 400
            for query in ("sort=status", "direction=sideways"):
                bad = await client.get(f"/api/beads/stream?{query}", headers=BEARER)
                assert bad.status == 400
            resp = await client.get(
                f"/api/beads/stream?cwd={repo}&sort=title&direction=asc", headers=BEARER,
            )
            assert resp.status == 200
            listing = [c for c in br.calls if "list" in c][-1]
            assert listing[listing.index("--sort") + 1] == "title"
            assert "--reverse" not in listing
        finally:
            await client.close()

    asyncio.run(run())


def test_a_page_is_a_page_of_what_the_filter_shows(repo):
    """The status filter is applied in the board, not after the page was cut.

    Filtered afterwards, a page of 2 rows over a board whose closed issues
    outnumber its open ones holds however many of those 2 happened to be
    open -- a different count on every page, and pages that draw nothing
    while the board still has matching issues left.
    """
    br = FakeBr()
    br.add(id="open-1", status="open")
    br.add(id="done-1", status="closed")
    br.add(id="open-2", status="open")
    br.add(id="done-2", status="closed")
    br.add(id="open-3", status="open")
    board = _board(br, repo)

    async def run():
        view = await board.stream_view(
            [], extra_roots=[str(repo)], limit=2,
            statuses=["open", "in_ready", "in_progress", "in_review", "blocked"],
        )
        entry = view["boards"][0]
        assert [i["id"] for i in entry["issues"]] == ["open-1", "open-2"]
        assert entry["has_more"] is True
        # The count is of the MATCHING issues, which is what a page control
        # counts pages with -- three open, not five on the board.
        assert entry["total"] == 3 and view["total"] == 3
        listing = [c for c in br.calls if "list" in c][-1]
        # bd takes the multi-status filter as ONE comma value (``--status=a,b``);
        # repeating the flag keeps only the last value, which is the silent
        # narrowing the join exists to prevent (cli_beads.join_status_values).
        assert _opts_all(listing, "--status") == [
            "open,in_ready,in_progress,in_review,blocked",
        ]

        board.invalidate(repo)
        tail = await board.stream_view(
            [], extra_roots=[str(repo)], offset=2, limit=2,
            statuses=["open", "in_ready", "in_progress", "in_review", "blocked"],
        )
        assert [i["id"] for i in tail["boards"][0]["issues"]] == ["open-3"]
        assert tail["has_more"] is False and tail["next_offset"] is None

    asyncio.run(run())


def test_every_status_is_the_page_when_none_is_asked_for(repo):
    """No ``statuses`` is every status, closed ones included -- the ``all``
    tab, and what every caller that predates the filter still gets."""
    br = FakeBr()
    br.add(id="open-1", status="open")
    br.add(id="done-1", status="closed")
    board = _board(br, repo)

    async def run():
        view = await board.stream_view([], extra_roots=[str(repo)], limit=10)
        assert [i["id"] for i in view["boards"][0]["issues"]] == ["open-1", "done-1"]
        assert view["boards"][0]["total"] == 2
        listing = [c for c in br.calls if "list" in c][-1]
        assert "--status" not in listing and "--all" in listing

    asyncio.run(run())


def test_the_stream_route_takes_repeated_status_and_refuses_a_typo(home, tmp_path, repo):
    br = FakeBr()
    br.add(id="a", status="open", assignee="worker-a")
    br.add(id="b", status="in_review", assignee="worker-b")
    br.add(id="c", status="closed")
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            resp = await client.get(
                f"/api/beads/stream?cwd={repo}&status=open&status=in_review",
                headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 200, doc
            entry = next(b for b in doc["boards"] if b["root"] == str(repo))
            assert [i["id"] for i in entry["issues"]] == ["a", "b"]
            assert entry["total"] == 2
            assert doc["statuses"] == ["open", "in_review"]
            mine = await client.get(
                f"/api/beads/stream?cwd={repo}&assignee=worker-b&limit=1",
                headers=BEARER,
            )
            filtered = next(b for b in (await mine.json())["boards"] if b["root"] == str(repo))
            assert [i["id"] for i in filtered["issues"]] == ["b"]
            assert filtered["total"] == 1 and not filtered["has_more"]
            # A status the board cannot hold is a typo, and a typo that
            # silently lists nothing reads as an empty board.
            bad = await client.get(
                f"/api/beads/stream?cwd={repo}&status=in_progres", headers=BEARER,
            )
            assert bad.status == 400
            assert "in_progres" in (await bad.json())["error"]
        finally:
            await client.close()

    asyncio.run(run())


def test_a_listing_carries_an_excerpt_and_the_detail_carries_the_text(repo):
    """A listing draws an excerpt of a description and nothing more, so it
    serializes an excerpt. The whole text stays one request away."""
    body = "## goal\n" + ("x" * 4000)
    br = FakeBr()
    br.add(id="long", description=body)
    br.add(id="short", description="fits")
    board = _board(br, repo)

    async def run():
        view = await board.stream_view([], extra_roots=[str(repo)], limit=10)
        rows = {i["id"]: i for i in view["boards"][0]["issues"]}
        assert len(rows["long"]["description"]) == beads_mod.PREVIEW_CHARS
        assert body.startswith(rows["long"]["description"])
        assert rows["long"]["description_full"] is False
        # A description that fits is untouched and says nothing about it.
        assert rows["short"]["description"] == "fits"
        assert "description_full" not in rows["short"]
        # And the cached listing the daemon's own lifecycle work reads still
        # holds the text whole -- the cut is on the response only.
        cached = await board.issues(repo)
        assert next(r for r in cached if r["id"] == "long")["description"] == body
        # As does the detail read.
        assert (await board.show(repo, "long"))["description"] == body

    asyncio.run(run())


def test_edges_are_read_through_br_and_never_out_of_the_database_file(repo, monkeypatch):
    """br 0.7's engine keeps its own WAL index, and a SQLite reader opening
    the board's file made br's next call quarantine that index -- one
    ``.beads/.br-wal-index-*/`` directory per Beads page load. So the edges
    come from ``br dep list``, one call per issue that has any, and nothing
    in the daemon opens the database."""
    import sqlite3

    def refuse(*args, **kwargs):
        raise AssertionError("the daemon opened the board database directly")

    monkeypatch.setattr(sqlite3, "connect", refuse)
    br = FakeBr()
    br.add(id="epic")
    br.add(id="kid")
    br.add(id="loose")
    br.link("kid", "epic")
    br.link("kid", "epic", kind="blocks")
    board = _board(br, repo)

    async def run():
        view = await board.fleet_view([], extra_roots=[str(repo)])
        entry = next(b for b in view["boards"] if b["root"] == str(repo))
        assert entry["deps"] == [
            {"from": "kid", "to": "epic", "type": "parent-child"},
            {"from": "kid", "to": "epic", "type": "blocks"},
        ]
        # only the issue the listing says has edges is asked
        assert [c[c.index("dep"):c.index("dep") + 3] for c in br.calls if "dep" in c] == [
            ["dep", "list", "kid"]]

    asyncio.run(run())


def test_the_family_walks_the_parent_chain_and_the_whole_subtree(repo):
    """The detail pane draws an issue's family beside it, and the listing that
    pane holds is one page: the parent and the children are usually somewhere
    else, so the family is read from the issue's own edges instead
    (claunch-3hubh). Up the chain to the top, down the whole subtree."""
    br = FakeBr()
    br.add(id="root", title="the root", status="open")
    br.add(id="mid", title="the middle", status="in_progress")
    br.add(id="kid", title="the child", status="blocked")
    br.add(id="a", title="A")
    br.add(id="a1", title="A1", status="closed")
    br.add(id="b", title="B")
    br.link("mid", "root")
    br.link("kid", "mid")
    br.link("a", "kid")
    br.link("a1", "a")
    br.link("b", "kid")
    board = _board(br, repo)

    async def run():
        fam = await board.family(repo, "kid")
        assert [n["id"] for n in fam["ancestors"]] == ["root", "mid"]
        assert fam["ancestors"][0] == {
            "id": "root", "title": "the root", "status": "open", "priority": 2,
        }
        assert [(n["id"], [k["id"] for k in n["children"]])
                for n in fam["children"]] == [("a", ["a1"]), ("b", [])]
        assert fam["children"][0]["children"][0]["status"] == "closed"

    asyncio.run(run())


def test_only_parent_child_edges_make_a_family(repo):
    """``blocks`` and ``related`` wire two issues together without making one
    the other's parent, and the pane only draws a hierarchy."""
    br = FakeBr()
    br.add(id="epic")
    br.add(id="kid")
    br.add(id="other")
    br.link("kid", "epic", kind="blocks")
    br.link("kid", "other", kind="related")
    board = _board(br, repo)

    async def run():
        fam = await board.family(repo, "kid")
        assert fam == {"ancestors": [], "children": []}

    asyncio.run(run())


def test_a_cycle_in_the_edges_is_drawn_once(repo):
    """A malformed board can point two issues at each other. The walk keeps a
    set of what it has placed, so the cycle costs its edges and stops."""
    br = FakeBr()
    br.add(id="a")
    br.add(id="b")
    br.link("a", "b")
    br.link("b", "a")
    board = _board(br, repo)

    async def run():
        fam = await board.family(repo, "a")
        placed = [n["id"] for n in fam["ancestors"]]
        placed += [n["id"] for n in fam["children"]]
        assert sorted(placed) == ["b"]

    asyncio.run(run())


def test_the_family_is_cached_and_a_write_drops_it(repo):
    """The pane reads it on the board's poll; the edges change on a write, and
    the cache goes with the listing's."""
    br = FakeBr()
    br.add(id="epic")
    br.add(id="kid")
    br.link("kid", "epic")
    board = _board(br, repo)

    async def run():
        await board.family(repo, "kid")
        reads = len([c for c in br.calls if "dep" in c])
        assert reads == 3   # up to the parent, past it, and the children
        await board.family(repo, "kid")
        assert len([c for c in br.calls if "dep" in c]) == reads
        board.invalidate(repo)
        await board.family(repo, "kid")
        assert len([c for c in br.calls if "dep" in c]) == reads * 2

    asyncio.run(run())


def test_a_title_is_enough_to_file_an_issue_from_the_board(repo):
    """The form's smallest answer: a title. Everything else has a default,
    and the description is the workflows' four sections so the assignee's
    intake finds the headings it reads."""
    br = FakeBr()
    board = _board(br, repo)

    async def run():
        spec = beads_mod.check_new_issue({"title": "  make the board fast  "})
        made = await board.create_issue(repo, spec)
        assert made["created"] is True
        filed = br.issues[made["issue"]]
        assert filed["title"] == "make the board fast"
        assert filed["priority"] == 2 and filed["issue_type"] == "task"
        # The source label the workflows read, and the actor that says an
        # operator filed this rather than a session claiming the work.
        assert filed["labels"] == ["user"]
        assert filed["created_by"] == beads_mod.DASHBOARD_ACTOR
        for heading in ("## 목표", "## 범위(포함·제외)", "## 완료 증거 기준", "## 출처"):
            assert heading in filed["description"]
        assert "make the board fast" in filed["description"]

    asyncio.run(run())


def test_a_filed_issue_records_the_workspace_its_session_opens_in(repo, home, tmp_path):
    """The workspace goes on in the create, not in a second write: an issue
    must never exist with its directory missing."""
    from claude_launcher import workspaces

    target = tmp_path / "somewhere"
    target.mkdir()
    workspaces.add(str(target), "somewhere")
    br = FakeBr()
    board = _board(br, repo)

    async def run():
        spec = beads_mod.check_new_issue({
            "title": "ship it", "workspace": "somewhere",
            "description": "## 목표\nship it\n",
        })
        made = await board.create_issue(repo, spec)
        assert made["workspace"] == "somewhere"
        filed = br.issues[made["issue"]]
        # Read back the way the Start-a-session block reads it.
        assert beads_meta.workspace_of(filed) == "somewhere"
        # and the operator's own words are still under the block
        assert "ship it" in beads_meta.parse(filed["description"])[1]
        # one create, no follow-up update
        assert [c[0] for c in br.calls if c and c[0] in ("create", "update")] == []
        assert sum(1 for c in br.calls if "create" in c) == 1
        assert sum(1 for c in br.calls if "update" in c) == 0

    asyncio.run(run())


def test_the_board_refuses_a_request_it_cannot_file(repo, home):
    """Every refusal is check_new_issue's, so the route holds none of its
    own and a typo never becomes a category nothing filters on."""
    cases = [
        ({}, "needs a title"),
        ({"title": "x", "priority": 9}, "priority must be"),
        ({"title": "x", "priority": "high"}, "must be a number"),
        ({"title": "x", "type": "tsak"}, "unknown type"),
        ({"title": "x", "workspace": "nowhere"}, "no workspace named"),
        ({"title": "x", "status": "closed"}, "starts open"),
    ]
    for body, reason in cases:
        with pytest.raises(beads_mod.BoardRequestError) as caught:
            beads_mod.check_new_issue(body)
        assert reason in str(caught.value), body
    # And the answers it accepts, normalised: P-spelling, a comma string of
    # labels, the source label added once and only once.
    spec = beads_mod.check_new_issue({
        "title": "x", "priority": "P1", "labels": "user, ui", "type": "bug",
    })
    assert spec["priority"] == 1 and spec["type"] == "bug"
    assert spec["labels"] == ["user", "ui"]


def test_the_create_route_files_an_issue_and_names_its_board(home, tmp_path, repo):
    br = FakeBr()
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            resp = await client.post(
                "/api/beads",
                json={"title": "from the web", "cwd": str(repo), "priority": 1},
                headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 201, doc
            assert doc["root"] == str(repo)
            assert br.issues[doc["issue"]]["title"] == "from the web"
            assert br.issues[doc["issue"]]["priority"] == 1

            bad = await client.post(
                "/api/beads", json={"cwd": str(repo)}, headers=BEARER,
            )
            assert bad.status == 400
            assert "title" in (await bad.json())["error"]

        finally:
            await client.close()

    asyncio.run(run())


def test_the_create_route_refuses_a_directory_with_no_board(home, tmp_path):
    """A directory that is not in a repository with a ``.beads/`` has
    nowhere to file an issue, and a create that answered 201 there would
    report success for work the board never received."""
    br = FakeBr()
    board = beads_mod.Board(br, root_for=lambda cwd: None)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            resp = await client.post(
                "/api/beads",
                json={"title": "x", "cwd": str(tmp_path / "not-a-repo")},
                headers=BEARER,
            )
            assert resp.status == 404
            assert "no board" in (await resp.json())["error"]
            assert br.issues == {}
        finally:
            await client.close()

    asyncio.run(run())


def test_the_form_learns_its_boards_without_listing_a_single_issue(home, tmp_path, repo):
    """What the create form needs before it draws: the boards, who is on
    them, and the workspace registry. Listing issues here would pay the cost
    the paged board exists to avoid."""
    br = FakeBr()
    br.add(id="noise")
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            resp = await client.get(f"/api/beads/boards?cwd={repo}", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["default"] == str(repo)
            assert [b["root"] for b in doc["boards"]] == [str(repo)]
            assert "workspaces" in doc
            assert [c for c in br.calls if "list" in c] == []
        finally:
            await client.close()

    asyncio.run(run())


class _Boards:
    """Several boards, one :class:`FakeBr` each, told apart by the directory
    ``br`` runs in. A ``show`` of an id the board does not have answers the
    way the real ``br`` does: exit 3 and ``ISSUE_NOT_FOUND`` on stdout."""

    def __init__(self, boards: dict):
        self.boards = {str(root): br for root, br in boards.items()}
        #: every ``(cwd, argv)`` asked for, including of a board not listed
        self.calls: list = []

    async def __call__(self, argv, cwd):
        self.calls.append((str(cwd), list(argv)))
        br = self.boards.get(str(cwd))
        if br is None:
            return 1, "", f"no board at {cwd}"
        code, out, err = await br(argv, cwd)
        if code and "show" in argv and err.startswith("no issue"):
            iid = err.split()[-1]
            return 3, json.dumps({"error": {
                "code": "ISSUE_NOT_FOUND",
                "message": f"Issue not found: {iid}",
                "retryable": False, "context": {"searched_id": iid},
            }}), ""
        return code, out, err


@pytest.mark.parametrize("host_reason", ["not_found", "no_route"])
def test_an_unknown_id_on_a_remote_board_answers_like_a_local_board(
        home, tmp_path, repo, host_reason):
    """``GET /api/beads/<id>`` for an id a REMOTE board does not hold answers
    what a local board answers for its unknown id -- 404 with a not-found
    message -- and the remote board is not marked unreachable (claunch-gjox8).

    The host's refusal is the exact text the real hop carries:
    ``peer_beads_accept`` raises ``MeshError(wire_reason(...))`` and the
    worker's transport wraps it in ``peer <machine> rejected <path>: ...``.
    Before the split it said ``no_route`` and arrived as
    ``RemoteUnavailable("remote: host has no board route — ...")``; a host
    still on that code (``host_reason="no_route"``) must read the same now.
    The comment read the issue page makes beside the issue read gets the
    same answer, as it would for an id the host does not hold -- a
    successful one would clear the board's reason and hide the check.
    """
    from claude_launcher import workspaces
    from claude_launcher.daemon import beads_relay

    far = tmp_path / "far"
    far.mkdir()
    workspaces.add(str(far), "far")
    wire = beads_relay.wire_reason(beads_relay.RelayError(
        host_reason, "bd serve answered 404: no issue or wisp with that id"))
    asked = []

    async def transport(machine, path, body):
        asked.append((machine, path, body["op"]))
        raise RuntimeError(f"peer {machine!r} rejected {path}: {wire}")

    runner = _Boards({repo: FakeBr()})
    roots = [repo, far]
    board = beads_mod.Board(
        runner,
        root_for=lambda cwd: next(
            (r for r in roots if cwd and Path(cwd).is_relative_to(r)), None),
        remote_for=lambda name: "host" if name == "far" else None,
    )

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        # ``build_app`` binds the mesh's own transport, which has no relay
        # here; the host's answer is put on the link after it.
        board.bind_remote(transport)
        try:
            local = await client.get(
                f"/api/beads/nowhere-1?cwd={repo}&strict=1", headers=BEARER)
            local_doc = await local.json()
            remote = await client.get(
                f"/api/beads/nowhere-1?cwd={far}&strict=1", headers=BEARER)
            remote_doc = await remote.json()
        finally:
            await client.close()
        assert ("host", "/peer/beads/far", "get") in asked, (asked, remote.status, remote_doc)
        assert local.status == remote.status == 404, (local_doc, remote_doc)
        for doc in (local_doc, remote_doc):
            assert beads_mod.not_found(RuntimeError(doc["error"])), doc
        assert "route" not in remote_doc["error"], remote_doc
        assert "no issue or wisp with that id" in remote_doc["error"], remote_doc
        # The board answered: nothing marks it unreachable.
        assert board.backend_for(far).unavailable_reason() is None

    asyncio.run(run())


def test_an_issue_of_another_board_opens_on_the_board_it_is_on(home, tmp_path, repo):
    """The detail pane asks with the board it is showing, and most links to an
    issue carry no board -- a rail pill, a report's "issue ↗", an address typed
    by hand. With the gds6 board selected, `claunch-kg3oe.1.1` answered
    `br show ... failed (3): ISSUE_NOT_FOUND` while the issue sat on the
    claunch board (claunch-ob8sz). The daemon now looks on the fleet's other
    boards and says which one it found it on; an id no board has is still a
    404, and a board with no database is not created by looking in it."""
    from claude_launcher import workspaces

    other = tmp_path / "other"
    (other / ".beads").mkdir(parents=True)
    (other / ".beads" / "beads.db").write_bytes(b"")
    empty = tmp_path / "empty"
    empty.mkdir()
    workspaces.add(str(other), "other")
    workspaces.add(str(empty), "empty")
    here, there = FakeBr(), FakeBr()
    here.add(id="gds6-wt1.2", title="on the selected board")
    there.add(id="claunch-kg3oe.1.1", title="one board over")
    runner = _Boards({repo: here, other: there})
    roots = [repo, other, empty]
    board = beads_mod.Board(
        runner,
        root_for=lambda cwd: next(
            (r for r in roots if cwd and Path(cwd).is_relative_to(r)), None),
    )

    def shows(root):
        return [argv for cwd, argv in runner.calls if cwd == str(root) and "show" in argv]

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            resp = await client.get(
                f"/api/beads/claunch-kg3oe.1.1?cwd={repo}", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["root"] == str(other)
            assert doc["board"] == "other"
            assert doc["issue"]["title"] == "one board over"
            assert shows(repo) and shows(other)

            # A caller that identifies a board must not silently read the
            # same issue id from another board.
            runner.calls.clear()
            resp = await client.get(
                f"/api/beads/claunch-kg3oe.1.1?cwd={repo}&strict=1", headers=BEARER)
            assert resp.status == 404
            assert shows(repo) and not shows(other)

            # An id on the board asked about never reads another board.
            runner.calls.clear()
            resp = await client.get(f"/api/beads/gds6-wt1.2?cwd={repo}", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["root"] == str(repo)
            assert shows(other) == []

            # No board has it: the asked board's own error, as before.
            resp = await client.get(f"/api/beads/nowhere-1?cwd={repo}", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 404, doc
            assert "ISSUE_NOT_FOUND" in doc["error"]

            # The workspace with no database was not read, so not created.
            assert [c for c, _ in runner.calls if c == str(empty)] == []
            assert not (empty / ".beads" / "beads.db").exists()
        finally:
            await client.close()

    asyncio.run(run())


def test_the_detail_route_carries_the_issue_family(home, tmp_path, repo):
    """``/api/beads/<id>`` answers the family beside the issue, so the pane can
    draw a parent and children that are not on the page it is showing."""
    br = FakeBr()
    br.add(id="epic", title="the epic")
    br.add(id="kid", title="the child")
    br.link("kid", "epic")
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            resp = await client.get(f"/api/beads/epic?cwd={repo}", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["hierarchy"]["ancestors"] == []
            assert [(k["id"], k["title"], k["children"])
                    for k in doc["hierarchy"]["children"]] == [("kid", "the child", [])]

            resp = await client.get(f"/api/beads/kid?cwd={repo}", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert [n["id"] for n in doc["hierarchy"]["ancestors"]] == ["epic"]
            assert doc["hierarchy"]["children"] == []
        finally:
            await client.close()

    asyncio.run(run())


def test_only_a_missing_issue_is_looked_for_on_another_board(tmp_path, repo):
    """A board that failed for another reason (a lock, a broken database) is
    reported as it failed. Answering from a second board there would hide the
    failure behind an issue that happens to share the id."""
    other = tmp_path / "other"
    (other / ".beads").mkdir(parents=True)
    (other / ".beads" / "beads.db").write_bytes(b"")
    there = FakeBr()
    there.add(id="x-1")
    calls = []

    async def runner(argv, cwd):
        calls.append(str(cwd))
        if str(cwd) == str(repo):
            return 1, "", "database is locked"
        return await there(argv, cwd)

    roots = [repo, other]

    def root_for(cwd):
        return next((r for r in roots if cwd and Path(cwd).is_relative_to(r)), None)

    async def run():
        locked = beads_mod.Board(runner, root_for=root_for)
        with pytest.raises(cli_beads.BeadsError, match="database is locked"):
            await locked.show_on_any(repo, "x-1", [], [str(other)])
        assert str(other) not in calls
        # the same lookup against a board that merely lacks the id finds it
        missing = beads_mod.Board(_Boards({repo: FakeBr(), other: there}), root_for=root_for)
        root, issue = await missing.show_on_any(repo, "x-1", [], [str(other)])
        assert (root, issue["id"]) == (other, "x-1")

    asyncio.run(run())


class _BdBoards(_Boards):
    """:class:`_Boards`, but a ``show`` of an id the board does not have
    answers the way ``bd`` 1.3.4 does (measured, claunch-gkq4y): exit 1, the
    JSON error on stdout, the human line on stderr."""

    async def __call__(self, argv, cwd):
        self.calls.append((str(cwd), list(argv)))
        br = self.boards.get(str(cwd))
        if br is None:
            return 1, "", f"no board at {cwd}"
        code, out, err = await br(argv, cwd)
        if code and "show" in argv and err.startswith("no issue"):
            iid = err.split()[-1]
            return 1, json.dumps({
                "error": "no issues found matching the provided IDs",
                "hint": "some IDs may reference deleted/purged records with no "
                        "trace left in the live database — try 'bd history "
                        "<id>' to check",
                "schema_version": 1,
            }, indent=2), (
                f"Issue {iid} not found\n"
                "Hint: this ID may have never existed, or may reference a "
                "deleted/purged record with no trace left in the live database "
                f"— try 'bd history {iid}'\n"
            )
        return code, out, err


@pytest.mark.parametrize("text, expected", [
    # bd CLI, as Board._run_planned words it: stderr when there is one ...
    ("bd show x-1 --json failed (1): Issue x-1 not found\nHint: ...", True),
    # ... and stdout when stderr is empty
    ('bd show x-1 --json failed (1): {"error": "no issues found matching the '
     'provided IDs", "schema_version": 1}', True),
    # bd serve over the relay: the issue is missing
    ("board route missing — bd serve answered 404: no issue or wisp with that id",
     True),
    # br, and Board.show's own empty answer, as before
    ('br show x-1 --json failed (3): {"error": {"code": "ISSUE_NOT_FOUND"}}', True),
    ("no issue 'x-1'", True),
    # NOT a missing issue: the same 404 for a route bd serve does not have
    ("board route missing — bd serve answered 404: no such route on this server",
     False),
    # NOT a missing issue: other failures that happen to say "not found"
    ("bd list --json failed (1): Error: no beads database found", False),
    ("bd show x-1 --json failed (1): database is locked", False),
])
def test_a_missing_issue_is_told_apart_from_other_failures(text, expected):
    """Only an answer that says THE ISSUE is not there lets show_on_any move to
    the next board. A missing route or database moving on would hide a broken
    board behind a same-id issue on another one."""
    assert beads_mod.not_found(cli_beads.BeadsError(text)) is expected


def test_bd_not_found_on_the_asked_board_is_looked_for_on_the_next(home, tmp_path, repo):
    """claunch-gkq4y: with the gds6 board selected, ``claunch-szrmi`` (a
    claunch-board issue) answered ``br show claunch-szrmi --json failed (1):
    Issue claunch-szrmi not found`` because bd's not-found words were not
    known, so the page never looked on the claunch board. With bd's own
    answer the page now finds it there and says so in ``root``; an id no board
    has is still a 404, and a failure that is not a miss is raised as it is."""
    from claude_launcher import workspaces

    other = tmp_path / "other"
    (other / ".beads").mkdir(parents=True)
    (other / ".beads" / "beads.db").write_bytes(b"")
    workspaces.add(str(other), "other")
    here, there = FakeBr(), FakeBr()
    here.add(id="gds6-1", title="on the selected board")
    there.add(id="claunch-szrmi", title="one board over")
    runner = _BdBoards({repo: here, other: there})
    roots = [repo, other]

    def root_for(cwd):
        return next((r for r in roots if cwd and Path(cwd).is_relative_to(r)), None)

    board = beads_mod.Board(runner, root_for=root_for)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            resp = await client.get(
                f"/api/beads/claunch-szrmi?cwd={repo}", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["root"] == str(other)
            assert doc["issue"]["title"] == "one board over"

            resp = await client.get(f"/api/beads/nowhere-1?cwd={repo}", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 404, doc
            # the asked board's own error, named for the binary that ran
            assert "Issue nowhere-1 not found" in doc["error"]
            assert doc["error"].startswith("bd show nowhere-1")

            # the workspace write on an id the board lacks is a 404, not a 500
            resp = await client.post(
                "/api/beads/nowhere-1/workspace",
                json={"cwd": str(repo), "workspace": None}, headers=BEARER)
            assert resp.status == 404, await resp.text()
        finally:
            await client.close()

    asyncio.run(run())

    # A failure that is not a miss stops on the asked board.
    calls = []

    async def locked_runner(argv, cwd):
        calls.append(str(cwd))
        if str(cwd) == str(repo):
            return 1, "", "Error: database is locked"
        return await runner(argv, cwd)

    async def locked():
        b = beads_mod.Board(locked_runner, root_for=root_for)
        with pytest.raises(cli_beads.BeadsError, match="database is locked"):
            await b.show_on_any(repo, "claunch-szrmi", [], [str(other)])

    asyncio.run(locked())
    assert str(other) not in calls


def test_the_sweep_acts_on_what_the_session_was_assigned(repo):
    br = FakeBr()
    br.add(id="w", assignee="s1", status="in_progress")
    br.add(id="p", assignee="s1", created_by="s1", labels=["session", "user"])
    br.add(id="r", assignee="s1", status="in_review")
    br.add(id="o", assignee="s2", status="in_progress")
    board = _board(br, repo)

    async def run():
        done = await board.sweep(_Sess(_sdef("s1", repo), status="exited", exit_code=1))
        assert len(done) == 3
        assert br.issues["w"]["status"] == "open"
        assert br.comments["w"][0]["text"].startswith("SESSION ENDED: s1 exited (code 1)")
        assert br.comments["w"][0]["author"] == "s1"
        assert br.issues["p"]["status"] == "closed"
        assert br.issues["r"]["status"] == "in_review"
        assert br.issues["o"]["status"] == "in_progress"

    asyncio.run(run())


def test_a_restart_sweeps_every_retired_record_from_one_listing(repo):
    """Each retired record used to re-read the whole board, and a restart
    retires dozens -- 6.2 s of listing decoded on the loop in the first two
    minutes (claunch-fh8u1). The writes are the ones separate sweeps made."""
    br = FakeBr()
    names = [f"s{i}" for i in range(6)]
    for n in names:
        br.add(id=f"w-{n}", assignee=n, status="in_progress")
    br.add(id="o", assignee="alive", status="in_progress")
    board = _board(br, repo)

    async def run():
        br.calls.clear()
        done = await board.sweep_many(
            [_Sess(_sdef(n, repo), status="exited", exit_code=0) for n in names]
        )
        assert sorted(done) == names and all(len(w) == 2 for w in done.values())
        assert sum(1 for c in br.calls if "list" in c) == 1
        for n in names:
            assert br.issues[f"w-{n}"]["status"] == "open"
        assert br.issues["o"]["status"] == "in_progress"

        # The boot hook schedules one such task.
        br.add(id="w-late", assignee="late", status="in_progress")
        br.calls.clear()
        board.sessions_exited([_Sess(_sdef("late", repo), status="exited")])
        await asyncio.gather(*board._tasks)
        assert br.issues["w-late"]["status"] == "open"
        assert sum(1 for c in br.calls if "list" in c) == 1

    asyncio.run(run())


def test_a_delegate_and_its_creator_retired_together_leave_the_orphan_marked(repo):
    """claunch-aakcb. B filed a follow-up and delegated it to A; a restart
    retires both. A's sweep releases it -- and then it is an unassigned
    follow-up of B, which B's sweep has to mark. B planned from the listing
    where A still held it, so it used to write nothing. Either order."""
    for order in (["a", "b"], ["b", "a"]):
        br = FakeBr()
        br.add(id="x", assignee="a", created_by="b", labels=["delegated"])
        board = _board(br, repo)

        async def run():
            done = await board.sweep_many(
                [_Sess(_sdef(n, repo), status="exited", exit_code=0) for n in order]
            )
            texts = [c["text"] for c in br.comments.get("x", [])]
            assert br.issues["x"]["assignee"] in (None, "")
            assert sum("DELEGATION RELEASED" in t for t in texts) == 1
            assert sum("ORPHANED FOLLOW-UP" in t for t in texts) == 1, (order, texts)
            assert [c["author"] for c in br.comments["x"]] == ["a", "b"]
            assert sum(1 for c in br.calls if "list" in c) == 1
            assert len(done["b"]) == 1

        asyncio.run(run())


def test_replanning_a_changed_row_leaves_the_writer_out(repo):
    """The rows a write changed are planned again for the other sessions,
    never for the one that wrote them: a returned-to-open issue of its own is
    still its own, where a second look would release it to the pool."""
    br = FakeBr()
    br.add(id="w", assignee="a", created_by="a", status="in_progress")
    board = _board(br, repo)

    async def run():
        done = await board.sweep_many(
            [_Sess(_sdef(n, repo), status="exited", exit_code=0) for n in ("a", "b")]
        )
        assert br.issues["w"]["status"] == "open"
        assert br.issues["w"]["assignee"] == "a"
        assert len(done["a"]) == 2 and done["b"] == []

    asyncio.run(run())


def test_a_finished_sweep_stamps_the_ending(repo):
    """claunch-fh8u1.2. A sweep that ran to the end stamps ``swept_at`` on
    the session; the manager persists it, and the next restart does not
    queue that ending again (tests/test_session_archive.py). A sweep with a
    write that failed is not stamped, so the next boot tries again."""
    br = FakeBr()
    br.add(id="o", created_by="done")
    br.add(id="gone", assignee="broken", status="in_progress")
    board = _board(br, repo)
    done_s = _Sess(_sdef("done", repo), status="exited", exit_code=0)
    broken = _Sess(_sdef("broken", repo), status="exited", exit_code=0)
    nowhere = _Sess(_sdef("nowhere", ""), status="exited", exit_code=0)

    async def run():
        del br.issues["gone"]  # listed below, then missing when written
        rows = [{"id": "gone", "assignee": "broken", "status": "in_progress"},
                dict(br.issues["o"])]

        async def listing(root):
            return rows

        board.issues = listing
        await board.sweep_many([done_s, broken, nowhere])
        assert getattr(done_s, "swept_at", None)
        assert getattr(nowhere, "swept_at", None), "no board: nothing owed"
        assert not getattr(broken, "swept_at", None)
        assert sum("ORPHANED FOLLOW-UP" in c["text"] for c in br.comments["o"]) == 1

    asyncio.run(run())


def test_a_stamp_is_handed_to_the_swept_hooks_once(repo):
    """The stamp lives on the session object; the hook is what writes it to
    the registry. Called once per sweep that stamped anything, and not for a
    sweep whose every session had a write fail."""
    br = FakeBr()
    br.add(id="w", assignee="s1", status="in_progress")
    board = _board(br, repo)
    calls = []
    board.swept_hooks.append(lambda: calls.append(1))

    async def run():
        await board.sweep_many(
            [_Sess(_sdef(n, repo), status="exited", exit_code=0) for n in ("s1", "s2")]
        )
        assert calls == [1]

        async def broken(root, args, actor=None):
            raise beads_mod.cli_beads.BeadsError("locked")

        br.add(id="v", assignee="s3", status="in_progress")
        board.br = broken
        await board.sweep_many([_Sess(_sdef("s3", repo), status="exited")])
        assert calls == [1]

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# through the API, over real sessions
# --------------------------------------------------------------------------- #
def _register_py_harness():
    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")


async def _serve(mgr, mm, board):
    from aiohttp.test_utils import TestClient, TestServer

    app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm, beads=board)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


async def _wait_for(cond, what: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def test_create_and_spawn_link_an_issue_and_tell_the_agent(home, tmp_path, repo):
    _register_py_harness()
    br = FakeBr()
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            resp = await client.post(
                "/api/sessions",
                json={"name": "lead", "profile": "py", "cwd": str(repo), "task": "Lead the work"},
                headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 201, doc
            assert doc["beads"]["issue"] == "t-1"
            assert doc["beads"]["created"] is True
            assert doc["beads"]["mode"] == beads_mod.MINTED
            assert doc["issue"] == "t-1"
            assert mgr.get("lead").sdef.issue == "t-1"
            assert br.issues["t-1"]["assignee"] == "lead"

            # the child takes the free issue its parent hands it, and is told so
            br.add(id="claunch-5", title="worker's job")
            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "task": "do the job\nissue: claunch-5"},
                headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 201, doc
            assert doc["beads"]["issue"] == "claunch-5"
            assert doc["beads"]["created"] is False
            assert doc["beads"]["mode"] == beads_mod.TAKE
            assert mgr.get("w1").sdef.issue == "claunch-5"
            assert br.issues["claunch-5"]["assignee"] == "w1"

            # a second child pointed at the SAME issue joins it: w1 is running,
            # so the assignment stays where it is and nothing is duplicated
            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w2", "issue": "claunch-5", "task": "help out"},
                headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 201, doc
            assert doc["beads"]["mode"] == beads_mod.JOIN
            assert doc["beads"]["held_by"] == "w1"
            assert br.issues["claunch-5"]["assignee"] == "w1"
            assert mgr.get("w2").sdef.issue == "claunch-5"

            # the rail's view and the page's view
            resp = await client.get("/api/sessions/w1/meta", headers=BEARER)
            meta = await resp.json()
            assert meta["beads"]["issue"] == "claunch-5"
            assert [i["id"] for i in meta["beads"]["issues"]] == ["claunch-5"]
            resp = await client.get("/api/beads", headers=BEARER)
            fleet = await resp.json()
            assert [s["name"] for s in fleet["boards"][0]["sessions"]] == [
                "lead", "w1", "w2",
            ]
            # both sessions show on the joined issue, and the board still
            # names only one of them as its assignee
            joined = next(
                i for i in fleet["boards"][0]["issues"] if i["id"] == "claunch-5"
            )
            assert sorted(s["name"] for s in joined["sessions"]) == ["w1", "w2"]
            assert joined["assignee"] == "w1"
            resp = await client.get(f"/api/beads/t-1?cwd={repo}", headers=BEARER)
            detail = await resp.json()
            assert detail["issue"]["title"] == "Lead the work"
            assert [s["name"] for s in detail["sessions"]] == ["lead"]

            # the record survives a restart: the link is in the definition
            mgr.persist()
            fresh = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=False)
            fresh.restore_all()
            assert fresh.get("w1").sdef.issue == "claunch-5"
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_join_tells_the_holder_over_the_mesh_they_share(home, tmp_path, repo):
    """The daemon's other half of the ownership rule.

    It refuses to move the assignment, so the two sessions have to settle it —
    and the holder cannot see from its own terminal that there is anything to
    settle. The notice goes out as ``fyi`` from the board, not from the joiner:
    nobody owes the daemon a reply and the holder keeps the issue either way.
    """
    _register_py_harness()
    br = FakeBr()
    br.add(id="claunch-7", title="the one they both want")
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        mm.create("team")
        client = await _serve(mgr, mm, board)
        try:
            resp = await client.post(
                "/api/sessions",
                json={"name": "holder", "profile": "py", "cwd": str(repo),
                      "mesh": "team", "handle": "h1", "issue": "claunch-7",
                      "task": "own it"},
                headers=BEARER,
            )
            assert (await resp.json())["beads"]["mode"] == beads_mod.TAKE

            resp = await client.post(
                "/api/sessions",
                json={"name": "joiner", "profile": "py", "cwd": str(repo),
                      "mesh": "team", "handle": "h2", "issue": "claunch-7",
                      "task": "help out"},
                headers=BEARER,
            )
            doc = await resp.json()
            assert doc["beads"]["mode"] == beads_mod.JOIN
            assert doc["beads"]["held_by"] == "holder"
            assert doc["beads"]["notified"] == "team"

            resp = await client.get("/api/mesh/team/messages", headers=BEARER)
            msgs = (await resp.json())["messages"]
            notice = [m for m in msgs if m.get("from") == beads_mod.BOARD_SENDER]
            assert len(notice) == 1
            # claunch-exo1o: the sent handle is dropped; the holder is addressed
            # by its session name
            assert notice[0]["to"] == ["holder"] or notice[0]["to"] == "holder"
            assert notice[0]["type"] == "fyi"
            assert "session joiner was just created on claunch-7" in notice[0]["body"]
            assert "did NOT move the assignment" in notice[0]["body"]
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_no_shared_mesh_means_no_notice_and_the_session_still_starts(home, tmp_path, repo):
    _register_py_harness()
    br = FakeBr()
    br.add(id="claunch-7", title="held, but out of earshot", assignee="holder")
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            await client.post(
                "/api/sessions",
                json={"name": "holder", "profile": "py", "cwd": str(repo),
                      "task": "own it"},
                headers=BEARER,
            )
            resp = await client.post(
                "/api/sessions",
                json={"name": "joiner", "profile": "py", "cwd": str(repo),
                      "issue": "claunch-7", "task": "help out"},
                headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 201, doc
            assert doc["beads"]["mode"] == beads_mod.JOIN
            assert doc["beads"]["notified"] == ""
            assert br.issues["claunch-7"]["assignee"] == "holder"
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_issue_text_files_the_spec_and_sends_the_session_to_read_it(
    home, tmp_path, repo
):
    """End to end, both doors. The board gets the specification, the terminal
    gets the instruction, and the opening block is what joins the two — a
    session told "registered from this task" would skip the record it has in
    fact never seen."""
    from claude_launcher.daemon import onboard

    _register_py_harness()
    br = FakeBr()
    board = _board(br, repo)
    seen = {}
    real = onboard.arrange

    async def spy(plan, **kw):
        seen[kw["name"]] = plan.task
        return await real(plan, **kw)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        onboard.arrange = spy
        try:
            resp = await client.post(
                "/api/sessions",
                json={"name": "lead", "profile": "py", "cwd": str(repo),
                      "task": "start when ready",
                      "issue_text": "Rail must answer the board"
                                    + chr(10) * 2 + "every row, one call"},
                headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 201, doc
            assert doc["beads"]["from_issue_text"] is True
            issue = br.issues[doc["beads"]["issue"]]
            assert issue["title"] == "Rail must answer the board"
            assert "every row, one call" in issue["description"]
            assert "start when ready" not in issue["description"]
            # the opening block joins the two: the instruction it was given,
            # then the record it has NOT been given
            assert seen["lead"].startswith("start when ready" + chr(10) * 2)
            assert f"issue: {doc['beads']['issue']}" in seen["lead"]
            assert "says MORE than it does" in seen["lead"]
            assert "registered from this task" not in seen["lead"]

            # a child gets the same door, from its parent's own hand
            resp = await client.post(
                "/api/sessions/lead/children",
                json={"name": "w1", "task": "go",
                      "issue_text": "Wire the picker"},
                headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 201, doc
            assert br.issues[doc["beads"]["issue"]]["title"] == "Wire the picker"

            # The issue text is consumed only to write the board record.  A
            # session definition is persisted for restart/rebriefing, so it
            # must retain the issue id and opening task without duplicating
            # the specification outside the board.
            mgr.persist()
            mgr.flush_persist()  # the registry write runs off the loop (claunch-4p0st.4)
            saved = json.dumps(db.open_default().load_all())
            assert "Rail must answer the board" not in saved
            assert "every row, one call" not in saved
            assert "Wire the picker" not in saved
            assert doc["beads"]["issue"] in saved
            await mgr.shutdown_all()
        finally:
            onboard.arrange = real
            await client.close()

    asyncio.run(run())


def test_two_board_answers_at_once_are_refused_and_nothing_is_created(
    home, tmp_path, repo
):
    """The adopt branch would win and the written text would go nowhere. A
    400 before anything is staged is the whole of the fix — and the name must
    come back into circulation, or the refusal costs the caller its session
    name as well."""
    _register_py_harness()
    br = FakeBr()
    br.add(id="claunch-5", title="already written")
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            for extra in ({"issue": "claunch-5"}, {"beads": False},
                          {"task": "go" + chr(10) + "issue: claunch-5"}):
                resp = await client.post(
                    "/api/sessions",
                    json={"name": "nope", "profile": "py", "cwd": str(repo),
                          "issue_text": "the real spec", **extra},
                    headers=BEARER,
                )
                doc = await resp.json()
                assert resp.status == 400, doc
                assert "issue_text" in doc["error"]
                # nothing staged, nothing written, and the name is free again
                with pytest.raises(Exception):
                    mgr.get("nope")
                assert br.calls == []

            # the same name creates fine once the request means one thing
            resp = await client.post(
                "/api/sessions",
                json={"name": "nope", "profile": "py", "cwd": str(repo),
                      "issue_text": "the real spec"},
                headers=BEARER,
            )
            assert resp.status == 201, await resp.json()
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_the_candidates_route_offers_a_boards_open_issues_with_their_verdict(
    home, tmp_path, repo
):
    _register_py_harness()
    br = FakeBr()
    br.add(id="free", title="nobody's", status="open")
    br.add(id="shut", title="finished", status="closed")
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            await client.post(
                "/api/sessions",
                json={"name": "holder", "profile": "py", "cwd": str(repo),
                      "task": "own something"},
                headers=BEARER,
            )
            resp = await client.get(
                f"/api/beads/candidates?cwd={repo}", headers=BEARER
            )
            view = await resp.json()
            assert resp.status == 200, view
            rows = {i["id"]: i for i in view["issues"]}
            assert "shut" not in rows
            assert rows["free"]["mode"] == beads_mod.TAKE
            # the issue the running session just had minted is on offer too,
            # marked as its holder's
            held = [i for i in view["issues"] if i["held_by"] == "holder"]
            assert held and held[0]["mode"] == beads_mod.JOIN

            # a spawn form asks about the board of the directory the CHILD
            # will run in, which it names by its parent rather than by path
            resp = await client.get(
                "/api/beads/candidates?parent=holder", headers=BEARER
            )
            assert (await resp.json())["root"] == str(repo)
            resp = await client.get(
                "/api/beads/candidates?parent=nobody", headers=BEARER
            )
            assert resp.status == 404
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_the_opening_names_the_issue_only_when_the_task_did_not(home, tmp_path, repo):
    """What the agent reads first: a minted issue is announced as a line in
    the task; an adopted one already in the task is not repeated."""
    from claude_launcher.daemon import onboard

    _register_py_harness()
    br = FakeBr()
    br.add(id="claunch-5")
    board = _board(br, repo)
    seen = {}
    real = onboard.arrange

    async def spy(plan, **kw):
        seen[kw["name"]] = plan.task
        return await real(plan, **kw)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        onboard.arrange = spy
        try:
            await client.post(
                "/api/sessions",
                json={"name": "a", "profile": "py", "cwd": str(repo), "task": "minted"},
                headers=BEARER,
            )
            await client.post(
                "/api/sessions",
                json={"name": "b", "profile": "py", "cwd": str(repo),
                      "task": "adopted\nissue: claunch-5"},
                headers=BEARER,
            )
            assert seen["a"].startswith("minted\n\nissue: t-1 -- your board record")
            assert "claunch beads show t-1 --json" in seen["a"]
            assert seen["b"] == "adopted\nissue: claunch-5"

            # a JOIN is the exception: `issue: <id>` on its own reads as "this
            # is yours", so the note goes in even though the task names the id
            await client.post(
                "/api/sessions",
                json={"name": "c", "profile": "py", "cwd": str(repo),
                      "task": "second pair of hands\nissue: claunch-5"},
                headers=BEARER,
            )
            assert "NOT its assignee" in seen["c"]
            assert "b" in seen["c"]  # names the session that holds it
            await mgr.shutdown_all()
        finally:
            onboard.arrange = real
            await client.close()

    asyncio.run(run())


def test_the_opening_says_which_no_issue_answer_was_given(home, tmp_path, repo):
    """The answer the operator gave has to reach the session it is about.

    Nothing was appended when there was no issue, so a session could not tell
    a deliberate "no issue" from a mint that failed -- and improv-worker's
    ``issue-check``, which asks it to tell exactly those apart, had no record
    to read. It fell through to the branch that searches the board, which is
    the opposite of what one of the two answers means.
    """
    from claude_launcher.daemon import onboard

    _register_py_harness()
    br = FakeBr()
    board = _board(br, repo)
    seen = {}
    real = onboard.arrange

    async def spy(plan, **kw):
        seen[kw["name"]] = plan.task
        return await real(plan, **kw)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        onboard.arrange = spy
        try:
            await client.post(
                "/api/sessions",
                json={"name": "a", "profile": "py", "cwd": str(repo),
                      "task": "just do this", "beads": False},
                headers=BEARER,
            )
            await client.post(
                "/api/sessions",
                json={"name": "b", "profile": "py", "cwd": str(repo),
                      "beads": "none-auto"},
                headers=BEARER,
            )
            assert br.calls == []                    # neither minted anything

            # the older spelling keeps its meaning, under the task it came with
            assert seen["a"].startswith("just do this\n\nno issue:")
            assert "wait for instructions" in seen["a"]
            assert "Do NOT search the board" in seen["a"]

            # and the auto answer arrives even with no task at all: there the
            # block IS the instruction, and a session that never receives it
            # does the opposite of what was asked
            assert seen["b"].startswith("no issue:")
            assert "assign yourself" in seen["b"]
            await mgr.shutdown_all()
        finally:
            onboard.arrange = real
            await client.close()

    asyncio.run(run())


def test_the_opening_carries_the_checkouts_create_hook_warnings(home, tmp_path, repo):
    """A checkout whose create hook exited 0 with warnings (claunch-alovc):
    every session that starts in it reads them in its opening, once, as one
    block. A checkout without them opens as before."""
    from claude_launcher import worktree as worktree_mod
    from claude_launcher.daemon import onboard

    _register_py_harness()
    br = FakeBr()
    board = _board(br, repo)

    # a linked checkout inside the board's directory: its `.git` file points
    # at an admin directory holding the creation record the hook left
    checkout = repo / "wt"
    admin = tmp_path / "admin"
    admin.mkdir()
    checkout.mkdir()
    (checkout / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
    (admin / worktree_mod.CREATE_RECORD).write_text(json.dumps({
        "mode": "hook", "command": ["ue-setup", "worktree", "create"],
        "created_at": "2026-12-11T05:00:00+00:00",
        "warnings": ["post_step tsc failed: exit 2"],
    }), encoding="utf-8")

    seen = {}
    real = onboard.arrange

    async def spy(plan, **kw):
        seen[kw["name"]] = plan.task
        return await real(plan, **kw)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        onboard.arrange = spy
        try:
            for name, cwd in (("a", checkout), ("b", repo)):
                await client.post(
                    "/api/sessions",
                    json={"name": name, "profile": "py", "cwd": str(cwd),
                          "task": "just do this", "beads": False},
                    headers=BEARER,
                )
            assert seen["a"].count("[worktree]") == 1
            assert "ue-setup worktree create" in seen["a"]
            assert "2026-12-11T05:00:00+00:00" in seen["a"]
            assert "- post_step tsc failed: exit 2" in seen["a"]
            assert "[worktree]" not in seen["b"]
            assert seen["b"].startswith("just do this\n\nno issue:")
            await mgr.shutdown_all()
        finally:
            onboard.arrange = real
            await client.close()

    asyncio.run(run())


def test_a_bare_no_issue_session_still_gets_the_wait_note(home, tmp_path, repo):
    """`beads: false` with nothing else asked for still opens with the answer.

    No task, mesh, workflow or parent: before claunch-1g84z.2 the NONE_WAIT
    note was dropped for such a session, ``Plan.wanted`` stayed false and the
    opening was zero bytes -- so the operator's "do not search the board" never
    reached it, and the missing `no issue:` line read as a mint that failed
    (AGENTS.md: that line marks a deliberate no-issue answer).
    """
    from claude_launcher.daemon import onboard

    _register_py_harness()
    br = FakeBr()
    board = _board(br, repo)
    seen = {}
    real = onboard.arrange

    async def spy(plan, **kw):
        seen[kw["name"]] = plan.task
        return await real(plan, **kw)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        onboard.arrange = spy
        try:
            resp = await client.post(
                "/api/sessions",
                json={"name": "d", "profile": "py", "cwd": str(repo),
                      "beads": False},
                headers=BEARER,
            )
            assert resp.status == 201, await resp.text()
            data = await resp.json()
            assert br.calls == []                    # nothing minted
            assert data["beads"] == {"issue": None,
                                     "mode": beads_mod.NONE_WAIT}
            # the note is the whole task, and the opening was arranged from it
            assert seen["d"].startswith("no issue:")
            assert "wait for instructions" in seen["d"]
            assert "Do NOT search the board" in seen["d"]
            await mgr.shutdown_all()
        finally:
            onboard.arrange = real
            await client.close()

    asyncio.run(run())


def test_a_kill_winds_down_first_then_terminates_and_sweeps(home, tmp_path, repo, monkeypatch):
    # claunch-o6xws: the dashboard's kill button on a session holding an issue
    # does not end it -- the wind-down does, from its own task, turns later.
    # That later kill is still the person's: begin_winddown records the asker
    # before it hands off, and nothing after it may claim the ending. So the
    # kill here is the dashboard's (cookie), and the ending is checked to be
    # the person's. A bearer kill's wind-down is covered by the tests below.
    from claude_launcher.daemon.api import cookie_name

    _register_py_harness()
    store.update(lambda doc: doc.update({"daemon": {"beads_winddown_grace": 5.0}}))
    monkeypatch.setattr(beads_mod, "REACT_WINDOW", 0.3)
    br = FakeBr()
    br.add(id="w", title="the job", assignee="w1", status="in_progress")
    board = _board(br, repo)
    typed = []

    async def fake_deliver(self, text):
        typed.append((self.sdef.name, text))
        return True

    monkeypatch.setattr(Session, "deliver", fake_deliver)

    async def run():
        mgr = SessionManager(idle_threshold=0.2, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            mgr.create(SessionDef(name="w1", harness="py", cwd=str(repo)))
            resp = await client.post("/api/auth/session", json={"token": "sekrit"})
            cookies = {cookie_name("sekrit"): resp.cookies[cookie_name("sekrit")].value}
            resp = await client.post("/api/sessions/w1/kill", cookies=cookies)
            doc = await resp.json()
            assert resp.status == 200 and doc["winding_down"] is True
            assert not mgr.get("w1").exited
            assert "w1" in board.winddowns
            resp = await client.get("/api/sessions", headers=BEARER)
            rows = (await resp.json())["sessions"]
            assert rows[0]["winddown"]["issues"] == ["w"]

            await _wait_for(lambda: typed, "the block to be typed")
            assert typed[0][0] == "w1"
            assert "- w [in_progress] the job" in typed[0][1]
            # the harness never turns busy, so the react window ends the wait
            await _wait_for(lambda: mgr.get("w1").exited, "w1 to be terminated")
            assert mgr.get("w1").ended_by == {"kind": "user", "via": "web"}
            await _wait_for(lambda: br.issues["w"]["status"] == "open", "the sweep")
            assert br.comments["w"][0]["text"].startswith("SESSION ENDED: w1 exited")
            assert "w1" not in board.winddowns
            resp = await client.get("/api/sessions", headers=BEARER)
            [row] = (await resp.json())["sessions"]
            assert row["ended_by"] == {"kind": "user", "via": "web"}
        finally:
            await client.close()

    asyncio.run(run())


def test_an_archive_skips_the_winddown_and_ends_the_session_now(
    home, tmp_path, repo, monkeypatch
):
    # Kill and archive answer different questions. A kill asks the session to
    # settle its board first, because it may well carry on afterwards in some
    # other form; an archive says where the record is going, and a session on
    # its way there has no turn left to settle anything in. So the archive
    # route does not consult the wind-down — with a 60s grace configured, a
    # wind-down would leave the session running and this assertion would fail.
    _register_py_harness()
    store.update(lambda doc: doc.update({"daemon": {"beads_winddown_grace": 60.0}}))
    br = FakeBr()
    br.add(id="w", title="the job", assignee="w1", status="in_progress")
    board = _board(br, repo)
    typed = []

    async def fake_deliver(self, text):
        typed.append((self.sdef.name, text))
        return True

    monkeypatch.setattr(Session, "deliver", fake_deliver)

    async def run():
        mgr = SessionManager(idle_threshold=0.2, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            mgr.create(SessionDef(name="w1", harness="py", cwd=str(repo)))
            resp = await client.post("/api/sessions/w1/archive", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200
            assert doc["stopped"] is True and doc["archived_at"]
            assert mgr.get("w1").exited          # ended by this call, not later
            assert "w1" not in board.winddowns   # no settle-the-board turn
            assert typed == []                   # and nothing typed in to ask for one
            # The issues it held are released by the ordinary exit sweep, the
            # same one every other ending goes through.
            await _wait_for(lambda: br.issues["w"]["status"] == "open", "the sweep")
            assert br.comments["w"][0]["text"].startswith("SESSION ENDED: w1 exited")
        finally:
            await client.close()

    asyncio.run(run())


def test_a_second_kill_or_force_stops_at_once(home, tmp_path, repo, monkeypatch):
    _register_py_harness()
    store.update(lambda doc: doc.update({"daemon": {"beads_winddown_grace": 60.0}}))
    br = FakeBr()
    br.add(id="w", assignee="w1", status="in_progress")
    br.add(id="v", assignee="w2", status="in_progress")
    board = _board(br, repo)

    async def slow_deliver(self, text):
        await asyncio.sleep(30)
        return True

    monkeypatch.setattr(Session, "deliver", slow_deliver)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            mgr.create(SessionDef(name="w1", harness="py", cwd=str(repo)))
            mgr.create(SessionDef(name="w2", harness="py", cwd=str(repo)))
            resp = await client.post("/api/sessions/w1/kill", headers=BEARER)
            assert (await resp.json())["winding_down"] is True
            # the same button again: stop now
            resp = await client.post("/api/sessions/w1/kill", headers=BEARER)
            assert "winding_down" not in await resp.json()
            await _wait_for(lambda: mgr.get("w1").exited, "w1 killed")
            # force never winds down
            resp = await client.post("/api/sessions/w2/kill?force=1", headers=BEARER)
            assert "winding_down" not in await resp.json()
            await _wait_for(lambda: mgr.get("w2").exited, "w2 killed")
            await board.cancel_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_no_active_issue_means_the_kill_is_immediate_and_the_setting_turns_it_off(
    home, tmp_path, repo
):
    _register_py_harness()
    br = FakeBr()
    br.add(id="c", assignee="w1", status="closed")
    br.add(id="w", assignee="w2", status="in_progress")
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            mgr.create(SessionDef(name="w1", harness="py", cwd=str(repo)))
            resp = await client.post("/api/sessions/w1/kill", headers=BEARER)
            assert "winding_down" not in await resp.json()
            await _wait_for(lambda: mgr.get("w1").exited, "w1 killed")

            store.update(lambda doc: doc.update({"daemon": {"beads_winddown": False}}))
            mgr.create(SessionDef(name="w2", harness="py", cwd=str(repo)))
            resp = await client.post("/api/sessions/w2/kill", headers=BEARER)
            assert "winding_down" not in await resp.json()
            await _wait_for(lambda: mgr.get("w2").exited, "w2 killed")
            # the sweep is not a setting
            await _wait_for(lambda: br.issues["w"]["status"] == "open", "the sweep")
        finally:
            await client.close()

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["redefine", "migrate"])
@pytest.mark.parametrize("outcome", ["success", "launch-failure", "cancelled"])
def test_session_restart_preserves_work_unless_it_fails(
    home, tmp_path, repo, monkeypatch, operation, outcome,
):
    _register_py_harness()
    br = FakeBr()
    br.add(id="w", assignee="w1", status="in_progress")
    br.add(id="followup", created_by="w1", status="open")
    br.add(id="other", assignee="w2", status="in_progress")
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mgr.exit_hooks.append(board.session_exited)
        endings = []
        mgr.exit_hooks.append(lambda session: endings.append(session.sdef.name))
        old = mgr.create(_sdef("w1", repo))
        other = mgr.create(_sdef("w2", repo))
        shutdown = old.shutdown

        async def stop():
            await shutdown()
            # Unrelated sessions must still be cleaned up during the restart.
            await other.shutdown()
            await asyncio.gather(*list(board._tasks))
            assert br.issues["other"]["status"] == "open"
            assert br.issues["w"]["status"] == "in_progress"
            assert not br.comments.get("followup")
            if outcome == "cancelled":
                raise asyncio.CancelledError()

        monkeypatch.setattr(old, "shutdown", stop)
        if outcome == "launch-failure":
            def fail(*args, **kwargs):
                raise RuntimeError("restart failed")
            monkeypatch.setattr(mgr, "create", fail)
        target = tmp_path / "moved"
        target.mkdir()
        try:
            async def restart():
                if operation == "migrate":
                    return (await mgr.migrate("w1", str(target)))[0]
                return await mgr.redefine("w1", env={"RESTART_TEST": "1"})

            if outcome == "success":
                new = await restart()
                await asyncio.gather(*list(board._tasks))
                assert br.issues["w"]["status"] == "in_progress"
                assert not br.comments.get("followup")
                assert endings == ["w2"]
                # The replacement's subsequent real exit still releases work.
                await new.shutdown()
            else:
                error = RuntimeError if outcome == "launch-failure" else asyncio.CancelledError
                with pytest.raises(error):
                    await restart()
                assert mgr.get("w1") is old and old.exited
            await asyncio.gather(*list(board._tasks))
            assert br.issues["w"]["status"] == "open"
            assert endings == ["w2", "w1"]
            assert len(br.comments["w"]) == 1
            assert len(br.comments["followup"]) == 1
        finally:
            await mgr.shutdown_all()
            await board.cancel_all()

    asyncio.run(run())


def test_a_daemon_shutdown_is_not_an_exit_and_sweeps_nothing(home, tmp_path, repo):
    _register_py_harness()
    br = FakeBr()
    br.add(id="w", assignee="w1", status="in_progress")
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            mgr.create(SessionDef(name="w1", harness="py", cwd=str(repo)))
            await mgr.shutdown_all()
            assert mgr.get("w1").exited
            await asyncio.sleep(0.3)
            assert br.issues["w"]["status"] == "in_progress"
            assert not any("comments" in c for c in br.calls)
        finally:
            await client.close()

    asyncio.run(run())


def test_a_restart_sweeps_what_retiring_leaves_behind(home, tmp_path, repo):
    """The complement of the shutdown test above.

    A restart retires what it cannot relaunch — a running ``--no-restore``
    session, a relaunch that failed — and that ending never reaches the
    exit hook: the board does not even exist when restore runs. The retired
    record's in_progress issues are swept at boot instead, once the board
    does exist.
    """
    _register_py_harness()
    br = FakeBr()
    br.add(id="w", assignee="w1", status="in_progress")
    board = _board(br, repo)

    async def run():
        old = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        old.create(SessionDef(name="w1", harness="py", cwd=str(repo), restore=False))
        await old.shutdown_all()  # the record says w1 was running

        fresh = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        # Retire first, the way the daemon boots (restore_all runs before
        # the app — and with it the board — is built).
        fresh.restore_all()
        assert fresh.get("w1").exited  # retired, not relaunched
        mm = MeshManager(fresh, root=tmp_path / "mesh")
        client = await _serve(fresh, mm, board)
        try:
            await _wait_for(
                lambda: br.issues["w"]["status"] == "open", "the boot sweep"
            )
            assert any(
                "SESSION ENDED" in " ".join(c) and "comments" in c
                for c in br.calls
            )
        finally:
            await client.close()

    asyncio.run(run())


def test_a_boot_sweep_is_written_down_before_the_next_restart(home, tmp_path, repo):
    """claunch-fh8u1.2, end to end. The boot sweep stamps the retired record
    and the daemon persists the stamp itself -- nothing else persists here --
    so the restart after it does not owe that ending a sweep any more."""
    _register_py_harness()
    br = FakeBr()
    br.add(id="w", assignee="w1", status="in_progress")
    board = _board(br, repo)

    async def run():
        old = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        old.create(SessionDef(name="w1", harness="py", cwd=str(repo), restore=False))
        await old.shutdown_all()

        fresh = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        fresh.restore_all()
        mm = MeshManager(fresh, root=tmp_path / "mesh")
        client = await _serve(fresh, mm, board)
        try:
            await _wait_for(
                lambda: getattr(fresh.get("w1"), "swept_at", None), "the stamp"
            )
            # The next boot reads the registry as it stands now.
            later = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
            later.restore_all()
            assert later.get("w1").swept_at
            assert "w1" not in {d.sdef.name for d in later.take_retired_for_sweep()}
        finally:
            await client.close()

    asyncio.run(run())


def test_an_archived_record_is_left_inert_at_boot(home, tmp_path, repo):
    """Archive files a record away, and the boot sweep leaves it alone.

    A restart retires every exited record it does not relaunch and sweeps the
    board for each — releasing any issue still claiming a dead session as its
    worker. An archived record is the exception: archiving is the operator's
    "this is done, filed away", and its board sweep ran when it first exited.
    Re-sweeping it on every boot re-reads the board once per record, and at
    archive scale (hundreds of records) that is a slow boot for nothing, so a
    filed-away record is inert here: browsable, and no longer processed.

    The trade is that an issue an archived record still holds in_progress — a
    pre-fix daemon that never swept it on exit, then it was archived — is not
    auto-released at boot any more. A live session's normal exit still sweeps,
    so only the archive-then-never-swept edge is affected.
    """
    _register_py_harness()
    br = FakeBr()
    br.add(id="w", assignee="w1", status="in_progress")
    board = _board(br, repo)

    async def run():
        old = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        old.create(SessionDef(name="w1", harness="py", cwd=str(repo)))
        await old.shutdown_all()
        old.archive("w1")  # exited only; persists was_running False
        old.persist()  # and the archived_at stamp

        fresh = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        fresh.restore_all()
        assert fresh.get("w1").exited
        assert fresh.get("w1").archived_at  # the archive flag rode along
        # The archived record is not queued for the boot sweep.
        assert "w1" not in {d.sdef.name for d in fresh._retired_for_sweep}
        mm = MeshManager(fresh, root=tmp_path / "mesh")
        client = await _serve(fresh, mm, board)
        try:
            # Let any wrongly scheduled sweep task run, then assert the archived
            # record's issue was left exactly as it was — untouched, uncommented.
            await asyncio.sleep(0.2)
            assert br.issues["w"]["status"] == "in_progress"
            assert not any("SESSION ENDED" in " ".join(c) for c in br.calls)
        finally:
            await client.close()

    asyncio.run(run())


def test_the_rail_can_register_an_issue_after_the_fact(home, tmp_path, repo):
    _register_py_harness()
    br = FakeBr()
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            mgr.create(SessionDef(name="s1", harness="py", cwd=str(repo)))
            resp = await client.post("/api/sessions/s1/beads", json={}, headers=BEARER)
            assert resp.status == 400
            resp = await client.post(
                "/api/sessions/s1/beads", json={"title": "Look into it"}, headers=BEARER
            )
            doc = await resp.json()
            assert resp.status == 201, doc
            assert doc["issue"] == "t-1" and doc["beads"]["issue"] == "t-1"
            assert doc["primary"] is True
            assert mgr.get("s1").sdef.issue == "t-1"
            assert br.issues["t-1"]["assignee"] == "s1"
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_detail_panel_issue_is_the_users_and_assigned_on_the_spot(
    home, tmp_path, repo
):
    """claunch-4g76d. The panel's inline create files the issue as the
    person's (``created_by`` user, label ``user-direct``) with the session as
    assignee and status ``open`` -- the listing the worker's queue steps read.
    A session that already has its issue keeps it and gets the new one on its
    queue; either way a block is queued into the session, and an exited
    session is refused."""
    _register_py_harness()
    br = FakeBr()
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            mgr.create(SessionDef(name="s1", harness="py", cwd=str(repo)))
            sent = []
            mgr.get("s1").queue_delivery = lambda text: sent.append(text) or True

            resp = await client.post(
                "/api/sessions/s1/beads",
                json={"title": "Do the thing", "description": "and do it well",
                      "priority": "P1"},
                headers=BEARER,
            )
            first = await resp.json()
            assert resp.status == 201, first
            row = br.issues[first["issue"]]
            assert row["created_by"] == beads_mod.USER_ACTOR == "user"
            assert row["assignee"] == "s1"
            assert row["status"] == "open" and row["priority"] == 1
            assert row["labels"] == ["user-direct"]
            assert beads_mod.SESSION_LABEL not in row["labels"]
            assert "Do the thing\n\nand do it well" in row["description"]
            assert "filed for and assigned to session s1" in row["description"]
            # The assignee is written last, as every create here writes it.
            create = next(c for c in br.calls if "create" in c)
            flags = [a for a in create if a != "--json"]
            assert flags[-2:] == ["--assignee", "s1"]
            assert any(
                c.get("text", "").startswith("QUEUED by user:")
                for c in br.comments[first["issue"]]
            )
            assert first["primary"] is True and first["notified"] is True
            assert f"issue: {first['issue']} -- Do the thing" in sent[0]
            assert "this session's issue" in sent[0]

            # A second one: queued, the primary link left where it was.
            resp = await client.post(
                "/api/sessions/s1/beads", json={"title": "Then this"}, headers=BEARER
            )
            second = await resp.json()
            assert resp.status == 201, second
            assert second["primary"] is False
            assert mgr.get("s1").sdef.issue == first["issue"]
            assert br.issues[second["issue"]]["assignee"] == "s1"
            assert "queued behind your current work" in sent[1]
            assert "--assignee s1 --status open --status in_ready" in sent[1]

            # notify: false files it and types nothing.
            resp = await client.post(
                "/api/sessions/s1/beads",
                json={"title": "Quietly", "notify": False}, headers=BEARER,
            )
            assert (await resp.json())["notified"] is False and len(sent) == 2

            resp = await client.post(
                "/api/sessions/s1/beads",
                json={"title": "x", "priority": 9}, headers=BEARER,
            )
            assert resp.status == 400

            await mgr.shutdown_all()
            resp = await client.post(
                "/api/sessions/s1/beads", json={"title": "Too late"}, headers=BEARER
            )
            assert resp.status == 409
        finally:
            await client.close()

    asyncio.run(run())


def test_an_exit_leaves_a_users_queued_issue_alone():
    """The reason the creator is the user: stamped with the session, the
    sweep closed (``session`` label) or released (self-queued) work a person
    queued the moment the session exited."""
    rows = [{"id": "u-1", "status": "open", "assignee": "s1",
             "created_by": beads_mod.USER_ACTOR, "labels": ["user-direct"]}]
    assert beads_mod.sweep_plan(rows, "s1", exit_code=0) == []


def test_a_rebriefing_restates_the_issue(home, tmp_path):
    from claude_launcher.daemon import rebrief

    text = rebrief._task_section("go", issue="claunch-2a3")
    assert "issue: claunch-2a3 -- your board record" in text
    assert "claunch beads show claunch-2a3 --json" in text
    assert rebrief._task_section("", issue=None) == ""
    assert "issue: x-1" in rebrief._task_section("", issue="x-1")


# --------------------------------------------------------------------------- #
# queues: a session's issues in the order it takes them, and the one write
# --------------------------------------------------------------------------- #
def test_a_queue_is_the_boards_own_reading_in_the_workers_order():
    """The queue is never stored: it is ``assignee == name`` over the active
    statuses, most urgent first and then oldest first — the exact listing the
    worker's ``queue-next`` step runs, so the page and the worker read one
    queue. Closed work and other sessions' work are not in it; ``blocked``
    rides along for the page's own column."""
    rows = [
        {"id": "late", "assignee": "s1", "status": "open", "priority": 2,
         "created_at": "2026-01-02T00:00:00Z"},
        {"id": "early", "assignee": "s1", "status": "in_ready", "priority": 2,
         "created_at": "2026-01-01T00:00:00Z"},
        {"id": "urgent", "assignee": "s1", "status": "open", "priority": 0,
         "created_at": "2026-01-03T00:00:00Z"},
        {"id": "now", "assignee": "s1", "status": "in_progress", "priority": 1},
        {"id": "stuck", "assignee": "s1", "status": "blocked", "priority": 3},
        {"id": "done", "assignee": "s1", "status": "closed", "priority": 0},
        {"id": "theirs", "assignee": "s2", "status": "open", "priority": 0},
        {"id": "free", "status": "open", "priority": 0},
    ]
    queue = beads_mod.queue_of(rows, "s1")
    assert [i["id"] for i in queue] == ["urgent", "now", "early", "late", "stuck"]
    assert beads_mod.queue_summary(queue) == {
        "total": 5, "waiting": 3, "working": 1, "review": 0, "blocked": 1,
        "next": "urgent",
    }
    assert beads_mod.queue_summary([]) == {
        "total": 0, "waiting": 0, "working": 0, "review": 0, "blocked": 0,
        "next": None,
    }
    # a priority the board could not parse sorts last, not first
    odd = beads_mod.queue_of(
        [{"id": "x", "assignee": "s1", "status": "open", "priority": "?"},
         {"id": "y", "assignee": "s1", "status": "open", "priority": 4}], "s1")
    assert [i["id"] for i in odd] == ["y", "x"]


def test_created_of_is_a_sessions_own_follow_ups_it_does_not_hold():
    """``created_of`` reads the opposite gap from ``queue_of``: active issues
    the session filed but does not carry as assignee -- the shape a handoff
    follow-up takes when it is filed without one (see the workflows' wrapup
    rule), and the exact reason it goes untracked once nothing but the board
    remembers who filed it. Closed work, work it still holds itself, and
    other sessions' filings are not in it."""
    rows = [
        {"id": "handed-off", "created_by": "s1", "status": "open", "priority": 1,
         "created_at": "2026-01-01T00:00:00Z"},
        {"id": "urgent-handoff", "created_by": "s1", "status": "in_ready", "priority": 0,
         "created_at": "2026-01-02T00:00:00Z"},
        {"id": "still-mine", "created_by": "s1", "assignee": "s1", "status": "open"},
        {"id": "given-away", "created_by": "s1", "assignee": "s2", "status": "in_progress", "priority": 0},
        {"id": "closed-handoff", "created_by": "s1", "status": "closed"},
        {"id": "someone-elses", "created_by": "s2", "status": "open"},
    ]
    created = beads_mod.created_of(rows, "s1")
    # priority 0 before priority 1; within priority 0, no created_at sorts as
    # oldest (``_ts`` reads a missing timestamp as 0.0), same as ``queue_of``
    assert [i["id"] for i in created] == ["given-away", "urgent-handoff", "handed-off"]


def test_done_count_is_the_closed_issues_the_board_assigns_to_the_session():
    """The rail card's "N done" (claunch-9f8ag): closed issues whose assignee
    is the session -- not active ones, not another session's, and not a
    closed issue it only filed for someone else."""
    rows = [
        {"id": "a", "assignee": "s1", "status": "closed"},
        {"id": "b", "assignee": "s1", "status": "closed"},
        {"id": "c", "assignee": "s1", "status": "in_progress"},
        {"id": "d", "assignee": "s2", "status": "closed"},
        {"id": "e", "created_by": "s1", "status": "closed"},
    ]
    assert beads_mod.done_count(rows, "s1") == 2
    assert beads_mod.done_count(rows, "s2") == 1
    assert beads_mod.done_count(rows, "nobody") == 0


def test_the_lane_index_answers_what_the_three_lane_functions_answer():
    """``LaneIndex`` (claunch-ziti5) replaces a walk of the whole listing per
    lane with one pass per board; every lane must still read exactly what
    ``queue_of``/``created_of``/``done_count`` read -- same rows, same order,
    same count. The listings are random and deliberately dirty: ties on
    rank (the stable sort must break them by listing order), priorities that
    are missing or not numbers, timestamps missing, assignees and creators
    that are ``None``, empty, absent or not strings, statuses outside the
    known set. Twenty seeded listings run in one loop: the seeds take no
    different branch from each other, so they need not be twenty tests
    (claunch-ucp1l)."""
    for seed in range(20):
        _check_lane_index(seed)


def _check_lane_index(seed):
    import random

    rnd = random.Random(seed)
    names = ["s1", "s2", "s3", "", "human"]
    values = names + [None, 7, "nobody-else"]
    statuses = list(beads_mod.ACTIVE_STATUSES) + ["closed", "closed", "weird", None]
    rows = []
    for n in range(rnd.randint(0, 120)):
        row = {"id": f"x-{n}", "status": rnd.choice(statuses)}
        if rnd.random() < 0.9:
            row["assignee"] = rnd.choice(values)
        if rnd.random() < 0.8:
            row["created_by"] = rnd.choice(values)
        row["priority"] = rnd.choice([0, 1, 2, 2, 2, None, "x", "3"])
        if rnd.random() < 0.7:
            row["created_at"] = rnd.choice([
                "2026-11-01T00:00:00Z", "2026-11-02T00:00:00Z", "bad", None,
            ])
        rows.append(row)
    # queues_view hands the per-lane functions the active slice, done_count
    # the whole listing; the index is built from the whole listing.
    active = [r for r in rows if r.get("status") in beads_mod.ACTIVE_STATUSES]
    index = beads_mod.LaneIndex(rows)
    for name in names + ["absent"]:
        where = (seed, name)
        assert index.queue(name) == beads_mod.queue_of(active, name), where
        assert index.created(name) == beads_mod.created_of(active, name), where
        assert index.done(name) == beads_mod.done_count(rows, name), where
        # Copies, as the functions return: a lane's rows are not the listing's.
        listed = {id(r) for r in rows}
        assert not any(id(g) in listed for g in index.queue(name) + index.created(name)), where


def test_the_assignment_comment_names_both_ends_of_the_move():
    assert beads_mod.assign_note("a", "s2", "s1") == "QUEUED by dashboard: assigned to s2 (was s1)"
    assert beads_mod.assign_note("a", "s2", "") == "QUEUED by dashboard: assigned to s2"
    assert beads_mod.assign_note("a", "", "s1") == "UNQUEUED by dashboard: taken off s1"


def test_the_board_head_carries_the_issue_prefix(repo):
    """The web UI's markdown renderer links mentions of issue ids whose
    prefix is a known board's (claunch-jpqat has no digit). The head is
    where the page learns a board's prefix; a board without a config.yaml
    still answers, with the slug of its root's name."""
    board = _board(FakeBr(), repo)
    head = board.board_head(repo)
    assert head["board_exists"] is True
    assert head["issue_prefix"] == "repo"  # slug of the root's name
    (repo / ".beads" / "config.yaml").write_text(
        "# Beads Project Configuration\nissue_prefix: legacy\n", encoding="utf-8")
    board._refs = {}   # ref_for caches; force the re-read the config edit needs
    assert board.board_head(repo)["issue_prefix"] == "legacy"
    gone = repo.parent / "gone"
    gone.mkdir()
    assert "issue_prefix" not in board.board_head(gone)


def test_the_queues_view_draws_a_lane_per_session_and_the_pool(repo):
    """Sessions first in the daemon's order, then assignees the daemon does
    not know (a card must have a row to be dragged back from); an exited
    session with nothing left draws no lane, one still holding issues or its
    own unclaimed follow-ups does; the pool is what nobody has, in queue
    order."""
    br = FakeBr()
    br.add(id="a", title="s1 now", assignee="s1", status="in_progress", priority=1)
    br.add(id="b", title="s1 next", assignee="s1", status="open", priority=2)
    br.add(id="c", title="left behind", assignee="gone", status="open")
    br.add(id="d", title="a human holds it", assignee="lead", status="in_review")
    br.add(id="e", title="pool, urgent", status="open", priority=0)
    br.add(id="f", title="pool", status="in_ready", priority=3)
    br.add(id="g", title="closed", assignee="s1", status="closed")
    # s1 filed a follow-up but did not take it -- must not double up with
    # its own queue ("a", "b" above)
    br.add(id="h", title="s1's follow-up", created_by="s1", status="open", priority=0)
    # quiet exited having only ever filed a follow-up, never assigned
    # itself -- claunch-yfvf's exact case, so it must still get a lane
    br.add(id="i", title="quiet's follow-up", created_by="quiet", status="open")
    board = _board(br, repo)

    def boom(name, cwd):
        raise OSError("no run")

    async def run():
        s1 = _Sess(_sdef("s1", repo, issue="a"), status="busy")
        s2 = _Sess(_sdef("s2", repo))
        gone = _Sess(_sdef("gone", repo), status="exited")
        quiet = _Sess(_sdef("quiet", repo), status="exited")
        # paused with nothing assigned: exited like "gone", but a session the
        # operator means to resume, so still a row to drag work onto
        resting = _Sess(_sdef("resting", repo), status="exited")
        resting.paused_at = "2026-09-24T00:00:00+00:00"
        # killed with nothing left: no lane, as before
        done = _Sess(_sdef("done", repo), status="exited")
        steps = {"s1": {"workflow": "improv-worker", "step": "work"}}
        view = await board.queues_view(
            [s1, s2, gone, quiet, resting, done], extra_roots=[str(repo)],
            cflow_for=lambda name, cwd: steps.get(name),
        )
        assert view["statuses"] == list(beads_mod.ACTIVE_STATUSES)
        assert len(view["boards"]) == 1
        b = view["boards"][0]
        lanes = {l["session"]: l for l in b["lanes"]}
        assert [l["session"] for l in b["lanes"]] == [
            "s1", "s2", "gone", "quiet", "resting", "lead",
        ]
        # the partition the page draws by: status alone cannot tell paused
        # from killed -- both answer "exited"
        assert {n: l["category"] for n, l in lanes.items()} == {
            "s1": "running", "s2": "running", "gone": "killed",
            "quiet": "killed", "resting": "paused", "lead": None,
        }
        assert lanes["resting"]["status"] == "exited" and lanes["resting"]["issues"] == []
        assert [i["id"] for i in lanes["s1"]["issues"]] == ["a", "b"]
        assert [i["id"] for i in lanes["s1"]["created"]] == ["h"]
        assert lanes["s1"]["summary"]["next"] == "b"
        # the rail's work count: what is left beside what is done ("g")
        assert lanes["s1"]["summary"]["total"] == 2
        assert lanes["s1"]["summary"]["done"] == 1
        assert lanes["s2"]["summary"]["done"] == 0
        assert lanes["s1"]["status"] == "busy" and lanes["s1"]["issue"] == "a"
        assert lanes["s1"]["cflow"] == {"workflow": "improv-worker", "step": "work"}
        assert lanes["s2"]["issues"] == [] and lanes["s2"]["created"] == [] and lanes["s2"]["known"] is True
        assert lanes["gone"]["status"] == "exited"
        assert [i["id"] for i in lanes["gone"]["issues"]] == ["c"]
        assert lanes["gone"]["created"] == []
        # an exited session with an unclaimed follow-up and nothing assigned
        # still draws a lane -- the whole point of the fix
        assert lanes["quiet"]["status"] == "exited"
        assert lanes["quiet"]["issues"] == []
        assert [i["id"] for i in lanes["quiet"]["created"]] == ["i"]
        assert lanes["lead"]["known"] is False and lanes["lead"]["status"] is None
        assert lanes["lead"]["cflow"] is None
        # "h" and "i" are unassigned, so the pool -- a different question
        # ("who could claim this") from the creator's own lane ("who filed
        # this and has not claimed it") -- lists them too; the two are not
        # mutually exclusive
        assert [i["id"] for i in b["unassigned"]] == ["e", "h", "i", "f"]
        # the cflow reader failing costs the lane its step, not the page
        broken = await board.queues_view([s1], cflow_for=boom)
        assert broken["boards"][0]["lanes"][0]["cflow"] is None

    asyncio.run(run())


def test_the_queues_view_reads_run_summaries_off_the_event_loop(repo):
    """``cflow_for`` reads run state off the disk -- on the live daemon those
    reads held the loop for 1.7 s of one answer (claunch-pxir7.6). Every
    lane's call is made in one worker thread: not on the loop's thread, one
    after another (so a summarizer that keeps state needs no lock), each
    answer on its own lane, and the loop keeps turning while they run."""
    import threading

    br = FakeBr()
    br.add(id="a", assignee="s1", status="open")
    br.add(id="b", assignee="s2", status="open")
    br.add(id="c", assignee="s3", status="open")
    board = _board(br, repo)
    seen: list = []

    def slow(name, cwd):
        seen.append((name, threading.get_ident()))
        time.sleep(0.1)  # the listing the live daemon paid for
        if name == "s2":
            raise OSError("unreadable run state")
        return {"step": f"{name}-step"}

    async def run():
        loop_thread = threading.get_ident()
        ticks = 0
        stop = asyncio.Event()

        async def ticker():
            nonlocal ticks
            while not stop.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        tick = asyncio.create_task(ticker())
        sessions = [_Sess(_sdef(n, repo), status="busy") for n in ("s1", "s2", "s3")]
        view = await board.queues_view(sessions, extra_roots=[str(repo)], cflow_for=slow)
        stop.set()
        await tick
        return view, loop_thread, ticks

    view, loop_thread, ticks = asyncio.run(run())
    lanes = {l["session"]: l for l in view["boards"][0]["lanes"]}
    assert lanes["s1"]["cflow"] == {"step": "s1-step"}
    # one lane's unreadable run costs that lane its summary, not the page
    assert lanes["s2"]["cflow"] is None
    assert lanes["s3"]["cflow"] == {"step": "s3-step"}
    assert [n for n, _ in seen] == ["s1", "s2", "s3"]
    threads = {t for _, t in seen}
    assert len(threads) == 1 and loop_thread not in threads
    # 0.3 s of reads; on the loop the ticker would not have moved at all
    assert ticks >= 10, ticks


def test_the_queues_view_with_no_run_reader_reads_no_summaries(repo, monkeypatch):
    """Without ``cflow_for`` (or with no lane that has a session) no batch of
    run summaries is read: every lane's ``cflow`` stays ``None``."""
    br = FakeBr()
    br.add(id="a", assignee="lead", status="open")  # an assignee the daemon does not know
    board = _board(br, repo)
    called: list = []

    def no_batch(*a, **k):
        called.append(a)
        raise AssertionError("no run summaries expected")

    monkeypatch.setattr(beads_mod, "_cflow_summaries", no_batch)

    async def run():
        s1 = _Sess(_sdef("s1", repo), status="busy")
        plain = await board.queues_view([s1], extra_roots=[str(repo)])
        unknown_only = await board.queues_view(
            [], extra_roots=[str(repo)], cflow_for=lambda n, c: {"step": "x"},
        )
        return plain, unknown_only

    plain, unknown_only = asyncio.run(run())
    assert all(l["cflow"] is None for l in plain["boards"][0]["lanes"])
    assert [l["session"] for l in unknown_only["boards"][0]["lanes"]] == ["lead"]
    assert unknown_only["boards"][0]["lanes"][0]["cflow"] is None
    assert called == []


def test_lane_names_keeps_first_seen_order_and_only_the_boards_own_others():
    """One lane per name, where it first appears; an assignee no session of
    the board answers to gets a lane after them, sorted. The view's own
    partition, pinned without a board so the two halves cannot drift."""
    members = [
        _Sess(_sdef("b", Path("/repo"))),
        _Sess(_sdef("a", Path("/repo"))),
        _Sess(_sdef("b", Path("/repo"))),
    ]
    active = [
        {"id": "1", "status": "open", "assignee": "a"},
        {"id": "2", "status": "open", "assignee": "zed"},
        {"id": "3", "status": "open", "assignee": "lead"},
        {"id": "4", "status": "open"},
    ]
    names, others = beads_mod.lane_names(members, active)
    assert names == ["b", "a"]
    assert others == ["lead", "zed"]


def test_lane_names_does_not_scan_the_names_list_per_member():
    """claunch-udhfx: the queues build's hottest frame was a list membership
    scan per board member (6,602 sessions on this fleet's claunch board) and
    again per active row. Comparisons are counted rather than clocked, so the
    regression is caught on any machine: a set costs one hash per name, a
    list scan costs n comparisons on the way to n names."""

    class CountedName(str):
        comparisons = 0

        def __eq__(self, other):
            type(self).comparisons += 1
            return str.__eq__(self, other)

        def __ne__(self, other):
            type(self).comparisons += 1
            return not str.__eq__(self, other)

        def __hash__(self):
            return str.__hash__(self)

    count = 2000
    members = [
        _Sess(_sdef(CountedName("session-%05d" % i), Path("/repo")))
        for i in range(count)
    ]
    active = [
        {"id": str(i), "status": "open",
         "assignee": "session-%05d" % (i % count)}
        for i in range(count)
    ]
    names, others = beads_mod.lane_names(members, active)
    assert len(names) == count and others == []
    # A list scan over 2,000 names is ~2M comparisons; a set costs a few per
    # lookup. 10x the member count leaves room for hash collisions and for a
    # different-but-still-linear implementation.
    assert CountedName.comparisons < 10 * count


def test_the_queues_view_folds_what_the_page_folds_into_counts(repo):
    """``fold`` leaves out the cards of the rows the Queues tab draws folded
    -- lanes that are not running or paused, a pool past the cap -- and
    answers their counts; ``open_folds`` brings a fold the reader opened
    back in full; without ``fold`` (the rail) nothing changes
    (claunch-fa1xk: 1.1 MB of a 1.35 MB answer was those cards)."""
    br = FakeBr()
    br.add(id="a", assignee="s1", status="open")
    br.add(id="b", assignee="gone", status="open")
    br.add(id="c", assignee="gone", status="in_progress", created_by="gone")
    br.add(id="d", assignee="lead", status="open")
    for n in range(beads_mod.QUEUES_POOL_CAP + 1):
        br.add(id=f"u{n}", status="open")
    board = _board(br, repo)
    s1 = _Sess(_sdef("s1", repo), status="busy")
    gone = _Sess(_sdef("gone", repo), status="exited")

    async def view(**kw):
        v = await board.queues_view([s1, gone], extra_roots=[str(repo)], **kw)
        return v["boards"][0]

    async def run():
        b = await view(fold=True)
        lanes = {l["session"]: l for l in b["lanes"]}
        assert [i["id"] for i in lanes["s1"]["issues"]] == ["a"]
        assert "folded" not in lanes["s1"]
        for name, count in (("gone", 2), ("lead", 1)):
            assert lanes[name]["folded"] is True
            assert lanes[name]["count"] == count
            assert lanes[name]["issues"] == [] and lanes[name]["created"] == []
        # the head still says what is there
        assert lanes["gone"]["summary"]["working"] == 1
        assert b["unassigned"] == []
        assert b["unassigned_count"] == beads_mod.QUEUES_POOL_CAP + 1

        b = await view(fold=True, open_folds=["spent", "pool"])
        lanes = {l["session"]: l for l in b["lanes"]}
        assert [i["id"] for i in lanes["gone"]["issues"]] == ["b", "c"]
        assert "folded" not in lanes["gone"]
        assert len(b["unassigned"]) == beads_mod.QUEUES_POOL_CAP + 1
        assert "unassigned_count" not in b

        full = await view()
        assert not any(l.get("folded") for l in full["lanes"])
        assert len(full["unassigned"]) == beads_mod.QUEUES_POOL_CAP + 1

    asyncio.run(run())


def test_the_queues_view_carries_the_dot_readings_on_drawn_lanes(repo):
    """``activity_for`` is merged into every lane whose head is drawn -- the
    readings the page grades the session's status dot by when the rail holds
    no record of it (claunch-t76lb). A folded lane has no head to grade, a
    name that is not a session here has nothing to read, and a reader that
    fails costs the lane its dot rather than the page."""
    br = FakeBr()
    br.add(id="a", assignee="s1", status="open")
    br.add(id="b", assignee="gone", status="open")
    br.add(id="c", assignee="lead", status="open")
    board = _board(br, repo)
    s1 = _Sess(_sdef("s1", repo), status="busy")
    gone = _Sess(_sdef("gone", repo), status="exited")
    asked = []

    def activity(s):
        asked.append(s.sdef.name)
        return {"moved_rows": 7, "tool_calls": 3, "last_activity_at": "t"}

    async def run():
        v = await board.queues_view([s1, gone], extra_roots=[str(repo)],
                                    activity_for=activity, fold=True)
        lanes = {l["session"]: l for l in v["boards"][0]["lanes"]}
        assert lanes["s1"]["moved_rows"] == 7 and lanes["s1"]["tool_calls"] == 3
        assert lanes["s1"]["last_activity_at"] == "t"
        assert "moved_rows" not in lanes["gone"]   # folded: no head drawn
        assert "moved_rows" not in lanes["lead"]   # not a session here
        assert asked == ["s1"]
        v = await board.queues_view([s1, gone], extra_roots=[str(repo)],
                                    activity_for=activity)
        assert {l["session"] for l in v["boards"][0]["lanes"]
                if "moved_rows" in l} == {"s1", "gone"}

        def boom(s):
            raise OSError("no transcript")

        v = await board.queues_view([s1], extra_roots=[str(repo)], activity_for=boom)
        assert "moved_rows" not in v["boards"][0]["lanes"][0]

    asyncio.run(run())


def test_the_queues_view_reads_the_dot_readings_off_the_event_loop(repo):
    """``activity_for`` reads each drawn lane's transcript -- on the live
    daemon that read was 46% of a 3.5 s stall's samples (claunch-0ephi.22).
    Every lane's call is made in one worker thread, in order, and a lane
    whose reader fails loses only its own dot."""
    import threading

    br = FakeBr()
    br.add(id="a", assignee="s1", status="open")
    br.add(id="b", assignee="s2", status="open")
    br.add(id="c", assignee="s3", status="open")
    board = _board(br, repo)
    seen: list = []

    def activity(s):
        seen.append((s.sdef.name, threading.get_ident()))
        time.sleep(0.1)  # the transcript read the live daemon paid for
        if s.sdef.name == "s2":
            raise OSError("no transcript")
        return {"moved_rows": 1, "tool_calls": 2}

    async def run():
        loop_thread = threading.get_ident()
        ticks = 0
        stop = asyncio.Event()

        async def ticker():
            nonlocal ticks
            while not stop.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        tick = asyncio.create_task(ticker())
        sessions = [_Sess(_sdef(n, repo), status="busy") for n in ("s1", "s2", "s3")]
        view = await board.queues_view(sessions, extra_roots=[str(repo)],
                                       activity_for=activity)
        stop.set()
        await tick
        return view, loop_thread, ticks

    view, loop_thread, ticks = asyncio.run(run())
    lanes = {l["session"]: l for l in view["boards"][0]["lanes"]}
    assert lanes["s1"]["tool_calls"] == 2
    # the failing reader costs that lane its dot, not the page
    assert "tool_calls" not in lanes["s2"]
    assert lanes["s3"]["tool_calls"] == 2
    assert [n for n, _ in seen] == ["s1", "s2", "s3"]
    threads = {t for _, t in seen}
    assert len(threads) == 1 and loop_thread not in threads
    # 0.3 s of reads; on the loop the ticker would not have moved at all
    assert ticks >= 10, ticks


def test_the_queues_route_reads_the_dot_readings_off_the_session(monkeypatch):
    """The route's reader takes the four readings the rail's dot is graded
    by straight off the session -- not through ``ctxsize.attach``, which
    also reads the context window and is kept off the loop for that."""
    from claude_launcher.daemon import api as api_mod

    class _Tracker:
        def moved_rows(self, now):
            return 42

    class _Live:
        sdef = object()
        paused_at = None
        tracker = _Tracker()

        def last_activity_at(self):
            return "2026-09-26T00:00:00Z"

    class _Dead:
        sdef = object()
        paused_at = "2026-09-25T00:00:00Z"

        def last_activity_at(self):
            return None

    monkeypatch.setattr(api_mod.ctxsize, "tool_calls_for_session",
                        lambda sdef: 5 if sdef is _Live.sdef else None)
    monkeypatch.setattr(api_mod.ctxsize, "attach",
                        lambda s: (_ for _ in ()).throw(AssertionError("attach")))
    assert api_mod._lane_activity(_Live()) == {
        "last_activity_at": "2026-09-26T00:00:00Z", "paused_at": None,
        "moved_rows": 42, "tool_calls": 5,
    }
    assert api_mod._lane_activity(_Dead()) == {
        "last_activity_at": None, "paused_at": "2026-09-25T00:00:00Z",
    }


def test_the_queues_view_answers_a_stale_listing_and_rereads_it_behind(repo):
    """Past ``CACHE_TTL`` and within ``STALE_TTL`` the Queues view answers the
    listing it has and reads a fresh one in the background, once -- the rail
    polls every 5 s, so without it nearly every open of the tab waited on a
    ``br`` fork (claunch-fa1xk). Past ``STALE_TTL``, or after a write, it
    reads before it answers."""
    br = FakeBr()
    br.add(id="a", assignee="s1", status="open")
    now = [100.0]
    board = beads_mod.Board(br, root_for=lambda cwd: repo if cwd else None,
                            clock=lambda: now[0])
    s1 = _Sess(_sdef("s1", repo), status="busy")

    def lists():
        return sum(1 for c in br.calls if "list" in c)

    async def ids():
        v = await board.queues_view([s1], extra_roots=[str(repo)])
        return [i["id"] for i in v["boards"][0]["lanes"][0]["issues"]]

    async def run():
        assert await ids() == ["a"] and lists() == 1
        br.add(id="b", assignee="s1", status="open")
        now[0] += beads_mod.CACHE_TTL + 1
        # answered from what it had, and one read started behind it
        assert await ids() == ["a"]
        assert await ids() == ["a"]
        await _until(lambda: lists() == 2)
        assert await ids() == ["a", "b"]
        # too old to answer with: read first
        br.add(id="c", assignee="s1", status="open")
        now[0] += beads_mod.STALE_TTL + 1
        assert await ids() == ["a", "b", "c"] and lists() == 3
        # a write drops it outright
        br.add(id="d", assignee="s1", status="open")
        board.invalidate(repo)
        assert await ids() == ["a", "b", "c", "d"] and lists() == 4

    asyncio.run(run())


def test_the_session_view_answers_stale_only_when_asked(repo):
    """``/meta`` polls every 5 s, past ``CACHE_TTL``, so it asks with
    ``stale_ok`` and gets the listing it has while a fresh one is read behind
    it (claunch-74t39). The default -- a wind-down's active issues, a read
    right after a write -- still reads before it answers."""
    br = FakeBr()
    br.add(id="a", assignee="s1", status="open")
    now = [100.0]
    board = beads_mod.Board(br, root_for=lambda cwd: repo if cwd else None,
                            clock=lambda: now[0])
    s1 = _Sess(_sdef("s1", repo), status="busy")

    def lists():
        return sum(1 for c in br.calls if "list" in c)

    async def ids(**kw):
        v = await board.session_view(s1, **kw)
        return sorted(i["id"] for i in v["issues"])

    async def run():
        assert await ids(stale_ok=True) == ["a"] and lists() == 1
        br.add(id="b", assignee="s1", status="open")
        now[0] += beads_mod.CACHE_TTL + 1
        # answered from what it had; the reread runs behind it
        assert await ids(stale_ok=True) == ["a"]
        await _until(lambda: lists() == 2)
        assert await ids(stale_ok=True) == ["a", "b"]
        # the default waits on a fresh listing
        br.add(id="c", assignee="s1", status="open")
        now[0] += beads_mod.CACHE_TTL + 1
        assert await ids() == ["a", "b", "c"] and lists() == 3

    asyncio.run(run())


def test_the_meta_route_answers_from_a_stale_listing(home, tmp_path, repo):
    """The route half of the case above: ``/api/sessions/<name>/meta`` is the
    caller that passes ``stale_ok``. Past ``CACHE_TTL`` its answer carries the
    listing the board already has, with no ``br list`` before it, and the
    reread lands for the next poll (claunch-74t39)."""
    _register_py_harness()
    br = FakeBr()
    br.add(id="a", assignee="w1", status="open")
    now = [100.0]
    board = beads_mod.Board(br, root_for=lambda cwd: repo if cwd else None,
                            clock=lambda: now[0])

    def lists():
        return sum(1 for c in br.calls if "list" in c)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=False)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            mgr.create(SessionDef(name="w1", harness="py", cwd=str(repo)))

            async def meta_ids():
                resp = await client.get("/api/sessions/w1/meta", headers=BEARER)
                assert resp.status == 200
                return sorted(i["id"] for i in (await resp.json())["beads"]["issues"])

            assert await meta_ids() == ["a"]
            before = lists()
            br.add(id="b", assignee="w1", status="open")
            now[0] += beads_mod.CACHE_TTL + 1
            assert await meta_ids() == ["a"]
            await _wait_for(lambda: lists() > before, "the background reread")
            assert await meta_ids() == ["a", "b"]
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


class _Fleet:
    """A manager as ``adoption`` reads it: which names are running here."""

    def __init__(self, **states):
        self.states = states

    def get(self, name):
        if name not in self.states:
            raise KeyError(name)
        return _Sess(_sdef(name, Path(".")), status=self.states[name])


def test_assign_is_one_update_and_one_comment_and_never_a_status(repo):
    br = FakeBr()
    br.add(id="a", title="free", status="in_ready", priority=1)
    br.add(id="b", title="queued on s1", assignee="s1", status="open")
    board = _board(br, repo)

    async def run():
        moved = await board.assign(repo, "a", "s1", manager=_Fleet(s1="idle"))
        assert moved == {"issue": "a", "assignee": "s1", "was": "", "changed": True}
        assert br.issues["a"]["assignee"] == "s1"
        assert br.issues["a"]["status"] == "in_ready"      # untouched
        update, comment = br.calls[-2], br.calls[-1]
        assert update[3:5] == ["--actor", beads_mod.DASHBOARD_ACTOR]
        assert update[5:9] == ["update", "a", "--assignee", "s1"]
        assert "--status" not in update
        assert comment[5:8] == ["comments", "add", "a"]
        assert br.comments["a"][-1]["text"] == "QUEUED by dashboard: assigned to s1"

        # off the queue: an empty assignee, which br reads as "clear"
        moved = await board.assign(repo, "b", None, manager=_Fleet(s1="idle"))
        assert moved["changed"] is True and moved["was"] == "s1"
        assert br.issues["b"]["assignee"] == ""
        assert br.calls[-2][5:9] == ["update", "b", "--assignee", ""]
        assert br.comments["b"][-1]["text"] == "UNQUEUED by dashboard: taken off s1"

        # already there: nothing is written
        n = len(br.calls)
        moved = await board.assign(repo, "a", "s1", manager=_Fleet(s1="idle"))
        assert moved["changed"] is False
        assert len(br.calls) == n + 1          # the one listing read
        assert "--actor" not in br.calls[-1]   # ...and it was a read

        with pytest.raises(beads_mod.cli_beads.BeadsError, match="no issue"):
            await board.assign(repo, "nope", "s1", manager=_Fleet())

    asyncio.run(run())


def test_assign_refuses_to_move_work_off_a_running_session_unless_forced(repo):
    """The creation-time ownership rule, applied to the drag: an issue that
    is ``in_progress`` under a session that is still running has a branch
    with that work on it. A dead holder, or one that is only queued (not
    in_progress), is moved freely; ``force`` moves it regardless."""
    br = FakeBr()
    br.add(id="w", title="being worked", assignee="s1", status="in_progress")
    br.add(id="q", title="only queued", assignee="s1", status="open")
    br.add(id="o", title="orphan", assignee="dead", status="in_progress")
    board = _board(br, repo)

    async def run():
        fleet = _Fleet(s1="busy", dead="exited")
        with pytest.raises(beads_mod.AssignRefused, match="in_progress under s1"):
            await board.assign(repo, "w", "s2", manager=fleet)
        assert br.issues["w"]["assignee"] == "s1" and not br.comments.get("w")
        assert (await board.assign(repo, "q", "s2", manager=fleet))["changed"] is True
        assert (await board.assign(repo, "o", "s2", manager=fleet))["changed"] is True
        assert (await board.assign(repo, "w", "s2", manager=fleet, force=True))["changed"] is True
        assert br.issues["w"]["assignee"] == "s2"
        assert br.issues["w"]["status"] == "in_progress"   # still not this write to make

    asyncio.run(run())


def test_the_queues_route_and_the_assign_route(home, tmp_path, repo):
    _register_py_harness()
    br = FakeBr()
    br.add(id="free", title="unassigned", status="in_ready", priority=1)
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            resp = await client.post(
                "/api/sessions",
                json={"name": "w1", "profile": "py", "cwd": str(repo), "task": "work"},
                headers=BEARER,
            )
            assert resp.status == 201, await resp.text()
            resp = await client.get("/api/beads/queues", headers=BEARER)
            view = await resp.json()
            assert resp.status == 200, view
            lanes = {l["session"]: l for l in view["boards"][0]["lanes"]}
            assert [i["id"] for i in lanes["w1"]["issues"]] == ["t-1"]
            assert lanes["w1"]["known"] is True
            assert [i["id"] for i in view["boards"][0]["unassigned"]] == ["free"]

            # the drag: the pool's issue onto w1's row
            resp = await client.post(
                "/api/beads/free/assign",
                json={"session": "w1", "cwd": str(repo)}, headers=BEARER,
            )
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["assignee"] == "w1" and doc["was"] == "" and doc["root"] == str(repo)
            assert br.issues["free"]["assignee"] == "w1"
            assert br.issues["free"]["status"] == "in_ready"

            # the refusal: w1 is running and has taken t-1 up
            br.issues["t-1"]["status"] = "in_progress"
            resp = await client.post(
                "/api/beads/t-1/assign",
                json={"session": None, "cwd": str(repo)}, headers=BEARER,
            )
            assert resp.status == 409, await resp.text()
            assert "in_progress under w1" in (await resp.json())["error"]
            assert br.issues["t-1"]["assignee"] == "w1"
            resp = await client.post(
                "/api/beads/t-1/assign",
                json={"session": None, "cwd": str(repo), "force": True}, headers=BEARER,
            )
            assert resp.status == 200, await resp.text()
            assert br.issues["t-1"]["assignee"] == ""

            resp = await client.post(
                "/api/beads/nope/assign", json={"session": "w1", "cwd": str(repo)},
                headers=BEARER,
            )
            assert resp.status == 404
            resp = await client.post(
                "/api/beads/free/assign", json={"session": 3, "cwd": str(repo)},
                headers=BEARER,
            )
            assert resp.status == 400
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_the_default_runner_forks_off_the_event_loop_thread(tmp_path):
    """``br`` is started from a worker thread (claunch-y9ax9): on Windows the
    asyncio subprocess transport ran Popen -- pipe setup and CreateProcess --
    on the loop thread, which stalled every request for the length of each
    spawn. The answer still comes back decoded, exit code and both streams."""
    import subprocess
    import sys
    import threading

    seen = []
    real = subprocess.Popen

    class Watched(real):
        def __init__(self, *a, **kw):
            seen.append(threading.get_ident())
            super().__init__(*a, **kw)

    async def go():
        loop_thread = threading.get_ident()
        board = beads_mod.Board(root_for=lambda cwd: None)
        subprocess.Popen = Watched
        try:
            got = await board._run(
                [sys.executable, "-c",
                 "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"],
                str(tmp_path),
            )
        finally:
            subprocess.Popen = real
        return loop_thread, got

    loop_thread, (code, out, err) = asyncio.run(go())
    assert seen and seen[0] != loop_thread
    assert code == 3
    assert out.strip() == "out"
    assert err.strip() == "err"


def test_a_br_past_its_deadline_is_killed_and_answered_as_an_error(tmp_path):
    """A ``br`` that does not end is killed and stops being waited on at the
    deadline (claunch-9urxl): the live one had been killed and still never
    finished terminating, so waiting for it after the kill held the board's
    lock -- every meta and beads read -- for hours."""
    import sys

    async def go():
        board = beads_mod.Board(root_for=lambda cwd: None, deadline=0.5)
        start = time.monotonic()
        with pytest.raises(beads_mod.cli_beads.BeadsError, match="did not finish"):
            await board._run(
                [sys.executable, "-c", "import time; time.sleep(30)"], str(tmp_path)
            )
        return time.monotonic() - start

    assert asyncio.run(go()) < 10


def test_a_hung_br_does_not_hold_the_board_for_the_next_read(repo):
    """The lock :meth:`Board.br` takes is released when a command runs past
    the deadline, so the read queued behind it is answered (claunch-9urxl)."""
    calls = []

    async def runner(argv, cwd):
        calls.append(argv)
        if len(calls) == 1:
            await asyncio.sleep(3600)  # the br that never ends
        return 0, json.dumps([{"id": "t-1", "title": "x"}]), ""

    async def go():
        board = beads_mod.Board(
            runner, root_for=lambda cwd: repo if cwd else None, deadline=0.2
        )
        first = asyncio.ensure_future(board.br(repo, ["show", "t-1"]))
        await _until(lambda: len(calls) == 1)  # the first command is the hung one
        second = await asyncio.wait_for(board.br(repo, ["show", "t-1"]), 5)
        with pytest.raises(beads_mod.cli_beads.BeadsError, match="did not finish"):
            await first
        return second

    assert asyncio.run(go()) == [{"id": "t-1", "title": "x"}]
    assert len(calls) == 2


def test_assignee_filter_precedes_pagination_and_has_its_own_cache(repo):
    br = FakeBr()
    for n in range(8):
        br.add(id=f"other-{n}", assignee="s2", status="open")
    for n in range(3):
        br.add(id=f"mine-{n}", assignee="s1", status="open")
    board = _board(br, repo)

    async def run():
        page = await board.stream_view([], [str(repo)], limit=2, assignee="s1")
        entry = page["boards"][0]
        assert [r["id"] for r in entry["issues"]] == ["mine-0", "mine-1"]
        assert entry["total"] == 3 and entry["has_more"]
        tail = await board.stream_view([], [str(repo)], limit=2, offset=2, assignee="s1")
        assert [r["id"] for r in tail["boards"][0]["issues"]] == ["mine-2"]
        assert not tail["has_more"]
        other = await board.stream_view([], [str(repo)], limit=2, assignee="s2")
        assert other["total"] == 8
        assert other["boards"][0]["issues"][0]["id"] == "other-0"

    asyncio.run(run())


def test_selected_board_reads_only_its_issues_but_keeps_workspace_headers(repo, tmp_path):
    other = tmp_path / "other-board"
    (other / ".beads").mkdir(parents=True)
    (other / ".beads" / "beads.db").write_bytes(b"")
    br = FakeBr()
    br.add(id="a", status="open")
    board = beads_mod.Board(br, root_for=lambda cwd: Path(cwd))

    async def run():
        for selection, expected in [(str(other), other), ("", repo), ("removed", repo)]:
            board.invalidate(repo)
            board.invalidate(other)
            br.calls.clear()
            view = await board.stream_view([], [str(repo), str(other)], board_root=selection)
            assert [b["root"] for b in view["boards"]] == [str(repo), str(other)]
            for entry in view["boards"]:
                assert entry["issues"] == ([] if entry["root"] != str(expected) else [
                    {**br.issues["a"], "sessions": []},
                ])
            listings = [c for c in br.calls if "list" in c and "dep" not in c]
            assert len(listings) == 1
            assert str(expected) in listings[0][listings[0].index("--db") + 1]

    asyncio.run(run())


def test_the_daemon_declares_the_custom_statuses_and_notices_a_lost_policy(repo):
    """br 0.7 refuses an ``in_review`` filter on a board whose policy does not
    declare it, which is the Beads page's own column. The daemon declares it
    before its first call, looks again only when the file changed, and puts
    it back when it went away."""
    board = _board(FakeBr(), repo)
    policy = repo / ".beads" / cli_beads.POLICY_NAME

    async def run():
        await board.br(repo, ["list", "--status", "in_review"])
        assert "in_review" in policy.read_text(encoding="utf-8")
        seen = policy.stat().st_mtime_ns
        await board.br(repo, ["list"])
        assert policy.stat().st_mtime_ns == seen
        policy.unlink()
        await board.br(repo, ["list"])
        assert policy.is_file()

    asyncio.run(run())


# --- claunch-5p2j4: "an existing issue", none picked yet --------------------


def test_an_existing_answer_with_no_pick_is_its_own_answer(repo):
    """The forms used to send nothing for it, which reads as "new" and minted
    an issue from the task for work that already had one."""
    assert beads_mod.none_mode({"beads": "existing-pending"}) == beads_mod.ISSUE_PENDING
    assert beads_mod.none_mode({"beads": " Existing-Pending "}) == beads_mod.ISSUE_PENDING
    br = FakeBr()
    board = _board(br, repo)

    async def run():
        assert await board.ensure_issue(
            _Sess(_sdef("w1", repo)),
            body={"task": "go", "beads": "existing-pending"}, parent=None,
        ) is None
        assert br.calls == []                  # nothing minted, nothing read

    asyncio.run(run())


def test_the_pending_note_is_neither_no_issue_answer():
    """A session that read it as "no issue" would either wait forever with no
    way to record the issue or go and pick one off the board."""
    note = beads_mod.compose_none_note(beads_mod.ISSUE_PENDING, session="w1")
    assert note.startswith("start issue pending:")
    assert not note.startswith("no issue:")
    assert "Do NOT search the board" in note and "do not mint" in note
    assert "Wait for the user or your parent to name the issue" in note
    assert "flow_input" in note and "claunch cflow2 input issue <id>" in note
    assert "--assignee w1 --status in_progress" in note


def test_a_pending_answer_beside_a_named_issue_is_refused():
    check = beads_mod.check_request
    assert check({"beads": "existing-pending", "task": "go"}) is None
    for body, expect in (
        ({"beads": "existing-pending", "issue": "x-1"}, "'x-1'"),
        ({"beads": "existing-pending", "task": "go\nissue: x-9"}, "'x-9'"),
        ({"beads": "existing-pending", "context": "issue: x-9"}, "'x-9'"),
        ({"beads": "existing-pending", "issue_text": "spec"}, "issue_text"),
    ):
        with pytest.raises(beads_mod.BoardRequestError) as exc:
            check(body)
        assert "existing-pending" in str(exc.value) and expect in str(exc.value)


def test_a_pending_session_is_told_its_issue_is_coming(home, tmp_path, repo):
    from claude_launcher.daemon import onboard

    _register_py_harness()
    br = FakeBr()
    board = _board(br, repo)
    seen = {}
    real = onboard.arrange

    async def spy(plan, **kw):
        seen[kw["name"]] = plan.task
        return await real(plan, **kw)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        onboard.arrange = spy
        try:
            for name, extra in (("a", {"task": "do the thing"}), ("b", {})):
                resp = await client.post(
                    "/api/sessions",
                    json={"name": name, "profile": "py", "cwd": str(repo),
                          "beads": "existing-pending", **extra},
                    headers=BEARER,
                )
                doc = await resp.json()
                assert resp.status == 201, doc
                assert doc["beads"] == {"issue": None,
                                        "mode": beads_mod.ISSUE_PENDING}
            assert br.calls == []                # no mint from the task
            assert seen["a"].startswith("do the thing\n\nstart issue pending:")
            # with no task at all the block still arrives: it is the only
            # place the session learns that an issue is coming
            assert seen["b"].startswith("start issue pending:")
            await mgr.shutdown_all()
        finally:
            onboard.arrange = real
            await client.close()

    asyncio.run(run())


@pytest.mark.parametrize("ending", ["kill", "archive", "remove"])
def test_a_pause_keeps_the_issue_until_it_becomes_an_ending(home, repo, ending):
    """A pause is resumed like a hold (claunch-ijot0): the session's
    in_progress issue stays where it is. The sweep runs when the paused
    record is killed, archived or removed -- once."""
    _register_py_harness()
    br = FakeBr()
    br.add(id="w", assignee="w1", status="in_progress")
    board = _board(br, repo)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mgr.exit_hooks.append(board.session_exited)
        mgr.settle_hooks.append(board.session_settled)
        mgr.create(_sdef("w1", repo))
        try:
            mgr.pause("w1")
            await _wait_for(lambda: mgr.get("w1").exited, "w1 paused")
            await asyncio.gather(*list(board._tasks))
            assert br.issues["w"]["status"] == "in_progress"
            assert not br.comments.get("w")
            if ending == "kill":
                assert mgr.unpause("w1")
            elif ending == "archive":
                mgr.archive("w1")
                assert mgr.get("w1").paused_at
            else:
                mgr.remove("w1")
            await asyncio.gather(*list(board._tasks))
            assert br.issues["w"]["status"] == "open"
            assert len(br.comments["w"]) == 1
            if ending == "archive":
                assert not mgr.settle_pause("w1")  # swept once
        finally:
            await mgr.shutdown_all()
            await board.cancel_all()

    asyncio.run(run())


def test_a_paused_record_is_not_swept_at_boot(home, repo):
    """A restart retires records it does not relaunch and sweeps them; a
    paused one is left for its resume (claunch-ijot0)."""
    _register_py_harness()
    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    mgr._retire(_sdef("p", repo), {"paused_at": "2026-10-30T00:00:00+00:00"})
    mgr._retire(_sdef("k", repo), {})
    assert [d.sdef.name for d in mgr.take_retired_for_sweep()] == ["k"]


# --------------------------------------------------------------------------- #
# one board judgement per root (claunch-pxir7.1)
# --------------------------------------------------------------------------- #
def _shared_server_root(parent: Path, name: str) -> Path:
    """A root whose board lives on the shared server: only the two mode files
    in ``.beads/``, so :meth:`Board.has_board` has to ask the mode."""
    from claude_launcher import beads_service

    root = parent / name
    (root / ".beads").mkdir(parents=True)
    beads_service.write_board_mode(root / ".beads", shared_server=True)
    return root


def test_the_queues_view_parses_each_roots_yaml_at_most_once(tmp_path, monkeypatch):
    """The live daemon re-parsed a board's ``config.yaml`` once per SESSION
    (2,969 records on a handful of roots): 1,442 s of event-loop stall in
    6.4 h. Now each root is judged once per view, and the parse is cached on
    the files' stat besides -- so the count is bounded by the roots."""
    from claude_launcher import beads_service

    roots = [_shared_server_root(tmp_path, n) for n in ("a", "b")]
    br = FakeBr()
    br.add(id="x", assignee="s0", status="open")
    by_cwd = {}
    sessions = []
    for i in range(40):
        root = roots[i % 2]
        cwd = root / "wt" / str(i)
        by_cwd[str(cwd)] = root
        status = "exited" if i % 3 else "idle"
        sessions.append(_Sess(_sdef(f"s{i}", cwd), status=status))
    board = beads_mod.Board(br, root_for=lambda cwd: by_cwd.get(str(cwd)))

    parses = []
    real_parse = beads_service._config_says_shared_server
    monkeypatch.setattr(
        beads_service, "_config_says_shared_server",
        lambda d: parses.append(str(d)) or real_parse(d))
    judged = []
    real_has_board = board.has_board
    monkeypatch.setattr(
        board, "has_board",
        lambda root, doc=None: judged.append(str(root)) or real_has_board(root, doc))
    loads = []
    real_load = store.load
    monkeypatch.setattr(store, "load", lambda *a, **k: loads.append(1) or real_load(*a, **k))
    beads_service.forget_board_mode()

    async def run():
        return await board.queues_view(sessions)

    view = asyncio.run(run())
    assert sorted(b["root"] for b in view["boards"]) == sorted(str(r) for r in roots)
    assert len(parses) <= len(roots), parses
    assert sorted(judged) == sorted(str(r) for r in roots)
    # The settings are loaded once for the pass, not once per session.
    assert len(loads) < len(sessions)


def test_a_board_created_after_a_no_is_seen_on_the_next_ask(tmp_path):
    """The mode cache keys on absence too: a root asked about before its
    board existed answers yes as soon as the board's files are written."""
    from claude_launcher import beads_service

    root = tmp_path / "late"
    root.mkdir()
    board = _board(FakeBr(), root)
    beads_service.forget_board_mode()
    assert board.has_board(root) is False
    (root / ".beads").mkdir()
    beads_service.write_board_mode(root / ".beads", shared_server=True)
    assert board.has_board(root) is True


def test_the_gate_sees_a_switch_to_the_shared_server_at_once(tmp_path):
    """``_shared_server_board`` decides whether a ``bd`` call takes
    ``drain.enter()``. A stale "embedded" here skips the gate exactly when
    the board has just moved onto the server (th-8d0d1f m-794d678a)."""
    from claude_launcher import beads_db, beads_service

    root = tmp_path / "switch"
    (root / ".beads").mkdir(parents=True)
    ref = beads_db.plain_ref(root)
    beads_service.forget_board_mode()
    assert beads_mod._shared_server_board(ref) is False
    beads_service.write_board_mode(root / ".beads", shared_server=True)
    assert beads_mod._shared_server_board(ref) is True
    # bd config set rewrites the yaml alone; the gate follows the yaml back.
    (root / ".beads" / "config.yaml").write_text("dolt:\n    shared-server: false\n")
    assert beads_mod._shared_server_board(ref) is False


# --------------------------------------------------------------------------- #
# one board read, two loops (claunch-ntenp)
# --------------------------------------------------------------------------- #
def test_a_read_from_another_loop_joins_the_one_in_flight(repo):
    """The prebuild builder runs its handler on a loop of its own. A read it
    finds in flight must wait for the same answer instead of raising
    'attached to a different loop' -- the error that made /api/beads/queues
    fail to publish (claunch-ntenp)."""
    started = threading.Event()
    gate = threading.Event()
    results: dict = {}

    async def gated_br(root, args, **kwargs):
        assert args[:1] == ["list"]
        started.set()
        await asyncio.to_thread(gate.wait)  # the first read stays in flight
        return [{"id": "x-1", "title": "t", "status": "open"}]

    board = beads_mod.Board(lambda *a, **k: None, root_for=lambda cwd: repo)
    # Shadow the bound method: this test is about the shared read, not about
    # resolving a board, and the stub never forks anything.
    board.br = gated_br

    async def first():
        results["first"] = await board.issues(repo)

    def second_loop():
        async def second():
            results["second"] = await board.issues(repo)

        try:
            asyncio.run(second())
        except BaseException as exc:  # noqa: BLE001 -- asserted below
            results["error"] = exc

    async def run():
        task = asyncio.ensure_future(first())
        assert await asyncio.to_thread(started.wait, 10.0)
        thread = threading.Thread(target=second_loop, name="builder-loop")
        thread.start()
        # The second loop is meant to be waiting for the first read's answer,
        # so it cannot finish before the gate opens.
        await asyncio.sleep(0.2)
        gate.set()
        await task
        await asyncio.to_thread(thread.join, 30.0)
        assert not thread.is_alive(), "the second loop never came back"
        assert "second" in results or "error" in results

    asyncio.run(run())
    assert results.get("error") is None, repr(results.get("error"))
    assert results["second"] == results["first"] == [
        {"id": "x-1", "title": "t", "status": "open"}]


def test_the_fleet_view_does_not_wait_for_the_edges(tmp_path, monkeypatch):
    """Reading five boards' edges measured 51.2 s on a loaded daemon, and
    ``DEPS_TTL`` (30 s) is shorter than that read -- so every page load paid
    it again. The page answers from the last snapshot and the next set is
    read behind the answer (claunch-igq4t)."""
    d = tmp_path / "board0"
    d.mkdir()

    async def no_br(argv, cwd):
        raise AssertionError("a snapshot answer must not fork br")

    board = beads_mod.Board(no_br, root_for=lambda cwd: Path(cwd) if cwd else None)
    monkeypatch.setattr(board, "available", lambda: True)
    monkeypatch.setattr(board, "has_board", lambda root, doc: True)
    rows = [{"id": "claunch-1", "title": "held listing"}]
    board._cache[str(d)] = (board._clock(), rows)
    board._edge_snapshot[str(d)] = (
        board._clock() - (beads_mod.DEPS_TTL + 1.0),
        [{"from": "claunch-1", "to": "claunch-2", "type": "parent-child"}])

    async def slow_edges(root, rows_):
        await asyncio.sleep(10)
        return []

    monkeypatch.setattr(board, "edges", slow_edges)

    started = time.monotonic()
    view = asyncio.run(board.fleet_view([], extra_roots=[str(d)]))
    elapsed = time.monotonic() - started

    entry = view["boards"][0]
    assert entry["deps"] == [{"from": "claunch-1", "to": "claunch-2",
                              "type": "parent-child"}]
    assert elapsed < 2.0, f"the fleet view waited {elapsed:.1f}s for edges"


# --------------------------------------------------------------------------- #
# the board lock is not tied to one loop either (claunch-iwx08)
# --------------------------------------------------------------------------- #
def test_a_count_from_a_second_loop_does_not_meet_a_loop_bound_lock(repo):
    """``/api/beads/stream`` answers 500 because ``count`` reaches the board
    lock, and that lock is cached per root for the daemon's life. An
    ``asyncio.Lock`` binds to the loop of its first ``acquire``; the
    shared-reads builder runs its handler on a loop of its own, so whichever
    loop takes it first makes every later call from the other one raise
    ``RuntimeError: ... is bound to a different event loop``.

    This is the same mechanism ``test_the_policy_lock_can_be_taken_from_a_second_loop``
    pinned for ``_policy_locks`` (claunch-zsw76), on the lock that was left
    behind: one class, one loop-crossing, two primitives, and only one of
    them was fixed.

    ``count`` is the argv that finds it: ``_reads_only`` answers False for
    it, so it takes the lock even though the board exists.

    The ORDER is what makes it fail, and it is not the obvious order. An
    ``asyncio.Lock`` binds itself only when a loop actually QUEUES on a
    held lock; an uncontended ``acquire`` -- even from a second loop --
    returns before it ever asks which loop it is on. So the builder's first
    read binds nothing. The main loop has to be IN a read that holds the
    lock when the builder's read arrives and queues; that queue is what
    records the builder's loop, and every later main-loop read dies:

        RuntimeError: <asyncio.lock ... [unlocked, waiters:1]> is bound to
        a different event loop

    ``[unlocked, waiters:1]`` is the live daemon's own repr: the main loop
    queued behind an acquire on the builder's loop. This test reproduces
    that repr, not just the exception type.
    """
    main_holds = threading.Event()
    release_main = threading.Event()
    results: dict = {}
    calls: list = []

    async def fake_run(argv, cwd):
        calls.append(list(argv))
        # The main loop's first read holds the board lock until this test
        # lets go -- precisely the window the builder's read arrives in.
        if len(calls) == 1:
            main_holds.set()
            await asyncio.to_thread(release_main.wait, 10.0)
        return 0, json.dumps({"count": 1, "schema_version": 1}), ""

    board = beads_mod.Board(fake_run, root_for=lambda cwd: repo if cwd else None)

    def other_loop():
        async def go():
            results["builder"] = await board.br(repo, ["count", "--json"])
        try:
            asyncio.run(go())
        except BaseException as exc:  # noqa: BLE001 -- asserted below
            results["builder_error"] = exc

    async def run():
        first = asyncio.ensure_future(board.br(repo, ["count", "--json"]))
        assert await asyncio.to_thread(main_holds.wait, 10.0), (
            "the main loop never got into its first read")
        thread = threading.Thread(target=other_loop, name="builder-loop",
                                  daemon=True)
        thread.start()
        # The builder's read queues on the lock this loop holds: that is the
        # moment the lock records the builder's loop. The loop below stays
        # as the builder's, so every later read from the main loop raises.
        await asyncio.sleep(0.2)
        release_main.set()
        results["main_first"] = await first
        try:
            results["main_second"] = await asyncio.wait_for(
                board.br(repo, ["count", "--json"]), 3.0)
        except BaseException as exc:  # noqa: BLE001 -- asserted below
            results["main_second"] = exc

    asyncio.run(run())
    assert results["main_first"] == {"count": 1, "schema_version": 1}
    assert results["main_second"] == {"count": 1, "schema_version": 1}, (
        "a later read from the main loop met a board lock bound to the "
        f"builder's loop: {results['main_second']!r} (claunch-iwx08)")



def test_a_cancelled_board_lock_waiter_does_not_keep_the_lock(repo):
    """A caller cancelled while queued for the board lock must give it back.

    ``threading.Lock`` is what lets the board lock serve two loops
    (claunch-iwx08), but its ``acquire`` cannot be cancelled once it is in an
    executor thread. A plain ``await asyncio.to_thread(lock.acquire)``
    therefore leaves an orphan that takes the lock when it is released and
    returns it to nobody -- the next caller waits for ever. Measured on this
    code: the existing board-lock test's ``wait_for(..., 0.2)`` cancelled
    that waiter and the whole module hung for ten minutes.

    The assertion is the next caller's: it must get the lock inside a
    second, with nobody left holding it afterwards.
    """
    br = FakeBr()
    br.add(id="a")
    board = _board(br, repo)
    results: dict = {}

    async def run():
        lock = board._locks.setdefault(str(repo), threading.Lock())
        holder = threading.Event()
        step = threading.Event()

        def hold():
            lock.acquire()
            holder.set()
            step.wait(10.0)
            lock.release()

        thread = threading.Thread(target=hold, daemon=True)
        thread.start()
        assert await asyncio.to_thread(holder.wait, 10.0), "nobody took the lock"
        # Queue a caller on the held lock, then cancel it mid-wait.
        waiter = asyncio.ensure_future(board.br(repo, ["count", "--json"]))
        await asyncio.sleep(0.05)
        waiter.cancel()
        # The holder must let go BEFORE this test waits on the waiter: the
        # cancelled helper can only return the lock once that acquire has
        # finished, so the two would wait on each other for ever (measured:
        # this exact ordering hung the module for five minutes).
        step.set()
        await asyncio.to_thread(thread.join, 10.0)
        try:
            await asyncio.wait_for(waiter, 5.0)
        except (asyncio.CancelledError, RuntimeError, asyncio.TimeoutError):
            pass
        # The lock the holder released must be free for this caller.
        results["next"] = await asyncio.wait_for(
            board.br(repo, ["count", "--json"]), 3.0)
        results["free"] = not lock.locked()

    asyncio.run(run())
    assert results["next"] == {"count": 1, "schema_version": 1}
    assert results["free"], "the cancelled waiter kept the board lock"


# --------------------------------------------------------------------------- #
# the policy check's lock is not tied to one loop (claunch-zsw76)
# --------------------------------------------------------------------------- #
def test_the_policy_lock_can_be_taken_from_a_second_loop(tmp_path):
    """The shared-reads builder runs its handler on a loop of its own. An
    asyncio.Lock made on the daemon loop refuses to be taken there; a
    threading.Lock does not (claunch-zsw76)."""
    beads_dir = tmp_path / ".beads"
    beads_dir.mkdir()
    board = beads_mod.Board(lambda *a, **k: None)
    calls = {"done": 0}

    async def fake_locked(*args, **kwargs):
        calls["done"] += 1

    board._declare_policy = fake_locked
    results: dict = {}

    def other_loop():
        async def go():
            await board._ensure_policy(beads_dir, None, None)
        try:
            asyncio.run(go())
        except BaseException as exc:  # noqa: BLE001 -- asserted below
            results["error"] = exc

    async def main():
        await board._ensure_policy(beads_dir, None, None)   # first loop
        thread = threading.Thread(target=other_loop)
        thread.start()
        await asyncio.to_thread(thread.join, 30.0)
        assert not thread.is_alive()

    asyncio.run(main())
    assert results.get("error") is None, repr(results.get("error"))
    assert calls["done"] == 2


_POLICY_STARVE_SCRIPT = r'''
import asyncio, concurrent.futures, os, sys, threading, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from claude_launcher.daemon import beads as beads_mod

beads_dir = Path(sys.argv[2])
POOL, WAITERS = 4, 5

class StubBackend:
    """Stands in for LocalBackend, whose ``ensure`` asks the executor for a
    slot (``to_thread(cli_beads.ensure_policy, ...)``). The slot request is
    what used to be fatal: it happened while the policy lock was held."""
    transport = "local"
    async def ensure(self, _d):
        await asyncio.to_thread(time.sleep, 0.02)
        return True

board = beads_mod.Board(lambda *a, **k: None)
board._backend = StubBackend()

loop = asyncio.new_event_loop()
loop.set_default_executor(
    concurrent.futures.ThreadPoolExecutor(max_workers=POOL))

# The stamp moves the whole time, so no caller can take the "already
# checked" early return -- every one of them goes for the policy turn. That
# is the state a real daemon is in right after a policy file changes, which
# is when several boards' first calls arrive at once.
policy = beads_dir / "policy.yaml"
stop_touch = threading.Event()

def keep_moving():
    while not stop_touch.is_set():
        policy.write_text(str(time.time_ns()), encoding="utf-8")
        time.sleep(0.002)

done = {"n": 0}

async def one():
    await board._ensure_policy(beads_dir, None, None)
    done["n"] += 1

async def body():
    await asyncio.gather(*[asyncio.create_task(one()) for _ in range(WAITERS)])

threading.Thread(target=keep_moving, daemon=True).start()
time.sleep(0.01)
try:
    loop.run_until_complete(asyncio.wait_for(body(), 20.0))
except asyncio.TimeoutError:
    stop_touch.set()
    print(f"TIMEOUT: {done['n']}/{WAITERS} finished", flush=True)
    os._exit(3)
stop_touch.set()
print(f"OK: {done['n']}/{WAITERS} finished", flush=True)
'''


def test_waiters_for_the_policy_lock_do_not_spend_executor_slots(tmp_path):
    """A caller waiting for the policy turn must not hold an executor slot.

    The daemon's default executor is shared with every ``to_thread`` in it.
    ``_ensure_policy`` used to wait for the lock with
    ``await asyncio.to_thread(lock.acquire)`` -- one slot per waiter, held for
    the whole wait -- and then ask for more slots while holding it (the
    stamps, the backend lookup, ``backend.ensure``). Once the waiters filled
    the pool, the caller that WON could not get a slot to finish, and since
    it never finished nothing released the lock: measured on the daemon's
    24-slot pool, 24 waiters finish and 25 deadlock. ``edges()`` fans out 16
    of these at once, so a real board reaches 25 without any cancellation.

    The pool here is 4 and the waiters 5: the same one-over-the-pool shape,
    small enough to run in a test.

    The case runs in a child process because the wedged shape pins executor
    threads that a test process cannot join -- in-process, the harness hangs
    instead of reporting (measured twice). A clean exit is the verdict.
    """
    import subprocess

    beads_dir = tmp_path / ".beads"
    beads_dir.mkdir()
    script = tmp_path / "starve.py"
    script.write_text(_POLICY_STARVE_SCRIPT, encoding="utf-8")
    src = str(Path(beads_mod.__file__).resolve().parents[2])
    try:
        proc = subprocess.run(
            [sys.executable, str(script), src, str(beads_dir)],
            capture_output=True, text=True, timeout=120,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("the policy-lock waiters wedged the executor they run on")
    assert proc.returncode == 0, (
        "waiters for the policy turn starved the shared executor they run on: "
        f"rc={proc.returncode} out={proc.stdout.strip()!r} err={proc.stderr.strip()[-400:]!r}"
    )
    assert "OK: 5/5" in proc.stdout


def test_the_policy_write_runs_with_the_lock_free(tmp_path):
    """The write asks for executor slots, so it must run outside the lock.

    A caller that waits for the policy lock waits with nothing held -- that
    is what keeps a pool-full of waiters from wedging the caller that won
    (:func:`test_waiters_for_the_policy_lock_do_not_spend_executor_slots`).
    The property this pins directly: while ``_declare_policy`` is running,
    the board's policy lock is not held, so a second caller can take the turn
    bookkeeping without blocking on it.
    """
    beads_dir = tmp_path / ".beads"
    beads_dir.mkdir()
    board = beads_mod.Board(lambda *a, **k: None)
    seen: dict = {}

    async def slow_declare(*args, **kwargs):
        lock = board._policy_locks.setdefault(str(beads_dir), threading.Lock())
        seen["free_during_write"] = not lock.locked()

    board._declare_policy = slow_declare

    asyncio.run(board._ensure_policy(beads_dir, None, None))
    assert seen.get("free_during_write") is True, (
        "the policy lock was held while the declaration ran -- anything in "
        "there that asks the executor for a slot can deadlock the pool")



def test_a_current_policy_stamp_never_takes_the_lock(tmp_path):
    beads_dir = tmp_path / ".beads"
    beads_dir.mkdir()
    board = beads_mod.Board(lambda *a, **k: None)
    stamp = (True, 12345)
    board._policy_seen[str(beads_dir)] = stamp
    entered = {"n": 0}

    async def fake_locked(*args, **kwargs):
        entered["n"] += 1

    board._declare_policy = fake_locked

    async def run():
        real = asyncio.to_thread

        async def to_thread(fn, *a, **k):
            if getattr(fn, "__name__", "") == "stamp":
                return stamp
            return await real(fn, *a, **k)

        asyncio.to_thread = to_thread
        try:
            await board._ensure_policy(beads_dir, None, None)
        finally:
            asyncio.to_thread = real

    asyncio.run(run())
    assert entered["n"] == 0, "the fast path still took the lock"


def test_a_listing_read_whose_owner_stopped_is_not_waited_on_forever(repo, monkeypatch):
    """A shared listing read is bounded by ``SINGLE_MAX_AGE`` (claunch-8awuz).

    The prebuild builder runs a route's handler on an event loop of its own,
    and on this daemon that loop stopped at an await nobody has identified
    (SIGUSR1 showed only ``select()`` in 8 of 8 samples, so the ``await``
    itself is unknown). With the loop stopped, the ``settle`` its ``br``
    needs (``call_soon_threadsafe``) is never delivered AND the
    ``wait_for`` that would have raised "ran past 60s" never runs either --
    that budget lives on the same stopped loop. The ``issues()`` future the
    builder stood up therefore stayed pending, and every board read in the
    daemon's own loop hung on it: /api/beads, /api/beads/queues and
    /api/beads/issue-links answered nothing for 45-400 s.

    This models the dead owner by hand -- a future in ``_single`` that
    nothing will resolve -- and measures the request path: it reads the
    board itself instead of waiting forever, and the waiter already parked
    on that future is woken rather than abandoned.

    The clock is injected (``clock=lambda: now[0]``, the pattern the other
    board tests here use): moving it forward is how the cap is reached,
    with no real sleeping.
    """
    now = [1000.0]
    board = beads_mod.Board(
        FakeBr(), root_for=lambda cwd: repo, clock=lambda: now[0])
    monkeypatch.setattr(board, "available", lambda: True)
    monkeypatch.setattr(board, "has_board", lambda root, doc: True)
    key = str(repo)

    async def run():
        # The dead owner: a reader whose loop stopped after it stood this
        # future up, so nothing resolves it.
        dead = concurrent.futures.Future()
        board._single[key] = (now[0], dead)
        # Another request already parked on that future, the way every
        # daemon-route reader was parked on the builder's.
        parked = asyncio.ensure_future(asyncio.wrap_future(dead))

        # Past the cap, ``issues`` must stop trusting that owner.
        now[0] += beads_mod.SINGLE_MAX_AGE + 1.0
        started = time.monotonic()
        rows = await asyncio.wait_for(board.issues(repo), 5.0)
        elapsed = time.monotonic() - started

        # It answered, with the board's rows and not an error, well inside
        # a fresh fork's own deadline (the fallback's worst case is
        # ``SINGLE_MAX_AGE + BR_DEADLINE``).
        assert rows == []
        assert elapsed < 5.0, f"waited {elapsed:.1f}s past the cap"
        # The reader parked on the dead future was woken, not abandoned.
        # Without this the cap reproduces the very hang on another caller
        # (the parent's condition, s7458).
        await asyncio.sleep(0)
        assert dead.done() and dead.result() is None
        assert parked.done() and parked.result() is None
        # No entry was stood up in its place: the board gave up sharing.
        assert key not in board._single
        assert board._cache[key][1] == []

    asyncio.run(run())


def test_a_fresh_dead_entry_still_answers_within_the_cap(repo, monkeypatch):
    """The arrival state of the incident: the entry is young (claunch-8awuz).

    The other tests reach the cap by moving the clock past
    ``SINGLE_MAX_AGE`` before the request arrives, so they exercise the
    ``budget <= 0`` branch. The incident looked like this instead: a poller
    arrives every 2 s and the ``_single`` entry was just stood up, so the
    request lands with ``budget > 0`` and actually waits -- on a future a
    stopped loop will never resolve. Removing ``asyncio.wait_for`` there
    (back to the unbounded shield) hung every one of those readers, so this
    test is what keeps that line honest (reviewer's finding, th-9fc549).

    ``SINGLE_MAX_AGE`` is shrunk to 200 ms here so the wait is over in a
    moment instead of two minutes; the clock stays injected and no real
    sleeping is involved beyond that one short wait.
    """
    now = [1000.0]
    board = beads_mod.Board(
        FakeBr(), root_for=lambda cwd: repo, clock=lambda: now[0])
    monkeypatch.setattr(board, "available", lambda: True)
    monkeypatch.setattr(board, "has_board", lambda root, doc: True)
    monkeypatch.setattr(beads_mod, "SINGLE_MAX_AGE", 0.2)
    key = str(repo)

    async def run():
        # Young entry, dead owner: age 0, so the request takes the
        # ``budget > 0`` branch and waits on it.
        dead = concurrent.futures.Future()
        board._single[key] = (now[0], dead)
        parked = asyncio.ensure_future(asyncio.wrap_future(dead))

        started = time.monotonic()
        rows = await asyncio.wait_for(board.issues(repo), 5.0)
        elapsed = time.monotonic() - started

        assert rows == []
        # It waited on the shared future and gave up at the cap, rather
        # than answering at once (the cache) or never (the unbounded wait).
        assert elapsed >= 0.2, f"did not wait on the entry at all ({elapsed:.2f}s)"
        assert elapsed < 3.0, f"waited {elapsed:.1f}s past the cap"
        await asyncio.sleep(0)
        assert dead.done() and dead.result() is None
        assert parked.done() and parked.result() is None
        assert key not in board._single
        assert board._cache[key][1] == []

    asyncio.run(run())


def test_a_wedged_board_is_not_waited_on_twice(repo, monkeypatch):
    """Two stalls in a row do not cost two caps (claunch-8awuz, s7458).

    The cap alone is not enough. If a capped-out read stood a fresh entry
    up, the next request would join a zero-second entry that is just as
    wedged and wait a whole cap again -- 120 s per poller, forever, which is
    the stall this issue is about. A capped-out read must give up sharing
    instead, so the second request reads the board at once.
    """
    now = [1000.0]
    br = FakeBr()
    board = beads_mod.Board(br, root_for=lambda cwd: repo, clock=lambda: now[0])
    monkeypatch.setattr(board, "available", lambda: True)
    monkeypatch.setattr(board, "has_board", lambda root, doc: True)
    key = str(repo)

    async def run():
        # Stalled once: the entry is dead and past its cap.
        dead = concurrent.futures.Future()
        board._single[key] = (now[0], dead)
        now[0] += beads_mod.SINGLE_MAX_AGE + 1.0
        first = await asyncio.wait_for(board.issues(repo), 5.0)
        assert first == []
        # Nothing took its place to join...
        assert key not in board._single, "a fresh entry was stood up to join"
        # ...so a second poll after the 2 s cache expires reads at once.
        now[0] += beads_mod.CACHE_TTL + 1.0
        started = time.monotonic()
        second = await asyncio.wait_for(board.issues(repo), 5.0)
        elapsed = time.monotonic() - started
        assert second == []
        assert elapsed < 1.0, f"the second poll waited {elapsed:.1f}s"

    asyncio.run(run())


def test_a_slow_owner_does_not_pop_the_entry_a_later_reader_took(repo, monkeypatch):
    """``issues`` removes only its own ``_single`` entry (claunch-8awuz).

    A read that takes longer than the cap, and so is abandoned, must not
    delete the entry a later reader has since put there. The cleanup used to
    pop the key unconditionally, which would leave the next caller parked on
    a future nothing resolves -- the same hang, in a rarer window.
    """
    br = FakeBr()
    gate = threading.Event()

    async def held_runner(argv, cwd):
        await asyncio.get_running_loop().run_in_executor(None, gate.wait, 5.0)
        return 0, json.dumps([{"id": "later", "title": "x"}]), ""

    board = beads_mod.Board(held_runner, root_for=lambda cwd: repo)
    monkeypatch.setattr(board, "available", lambda: True)
    monkeypatch.setattr(board, "has_board", lambda root, doc: True)
    key = str(repo)

    async def run():
        slow = asyncio.ensure_future(board.issues(repo))
        await _until(lambda: key in board._single)
        # A later reader takes the entry over, as the cap's abandonment path
        # does when a fresh shared read starts.
        replacement = concurrent.futures.Future()
        board._single[key] = (board._clock(), replacement)
        replacement.set_result([{"id": "from-the-replacement"}])

        gate.set()
        assert await asyncio.wait_for(slow, 5.0) == [{"id": "later", "title": "x"}]
        assert key in board._single, "the slow owner popped the replacement"
        assert board._single[key][1] is replacement

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the detail route's reads run side by side (claunch-jx5y6)
# --------------------------------------------------------------------------- #
def test_an_issue_and_its_comments_are_read_at_the_same_time(repo):
    """``Board.show`` starts the comments read without waiting for the issue
    read. Each is one board process (0.5-0.9 s on the live board), and in turn
    they doubled the detail pane's wait. The issue read here only answers once
    the comments read has started; read in turn, it would wait forever."""
    br = FakeBr()
    br.add(id="a", title="the issue")
    board = _board(br, repo)
    real = board.br
    comments_started = asyncio.Event()

    async def gated(root, args, **kw):
        if args[:1] == ["comments"]:
            comments_started.set()
        elif args[:1] == ["show"]:
            await asyncio.wait_for(comments_started.wait(), 10)
        return await real(root, args, **kw)

    board.br = gated
    got = asyncio.run(board.show(repo, "a"))
    assert got["title"] == "the issue"
    assert got["comments"] == []


def test_a_missing_issue_is_still_an_error_when_its_comments_answered(repo):
    """The two reads start together, so a comments answer can arrive for an
    id the issue read refuses. The refusal still decides the call."""
    br = FakeBr()
    board = _board(br, repo)
    real = board.br

    async def answering(root, args, **kw):
        if args[:1] == ["comments"]:
            return []
        return await real(root, args, **kw)

    board.br = answering
    with pytest.raises(cli_beads.BeadsError):
        asyncio.run(board.show(repo, "nowhere-1"))


def test_the_detail_route_reads_the_family_beside_the_issue(home, tmp_path, repo):
    """``/api/beads/<id>`` starts the family read without waiting for the
    issue read. The issue read here only answers once the family read has
    started; read in turn (issue, then family) the route would not answer."""
    br = FakeBr()
    br.add(id="epic", title="the epic")
    br.add(id="kid", title="the child")
    br.link("kid", "epic")
    board = _board(br, repo)
    real_br, real_family = board.br, board.family
    family_started = asyncio.Event()

    async def family(root, issue_id, **kw):
        family_started.set()
        return await real_family(root, issue_id, **kw)

    async def gated(root, args, **kw):
        if args[:1] == ["show"]:
            await asyncio.wait_for(family_started.wait(), 10)
        return await real_br(root, args, **kw)

    board.family = family
    board.br = gated

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            resp = await client.get(f"/api/beads/kid?cwd={repo}", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["issue"]["title"] == "the child"
            assert [n["id"] for n in doc["hierarchy"]["ancestors"]] == ["epic"]
        finally:
            await client.close()

    asyncio.run(run())


def test_the_family_is_read_on_the_board_the_issue_was_found_on(home, tmp_path, repo):
    """The family read starts on the board the page named, before the issue
    answers. When the issue turns out to live one board over (show_on_any),
    the family drawn is that board's, not the empty one of the board asked."""
    from claude_launcher import workspaces

    other = tmp_path / "other"
    (other / ".beads").mkdir(parents=True)
    (other / ".beads" / "beads.db").write_bytes(b"")
    workspaces.add(str(other), "other")
    here, there = FakeBr(), FakeBr()
    here.add(id="local-1", title="on the selected board")
    there.add(id="far-epic", title="the far epic")
    there.add(id="far-kid", title="one board over")
    there.link("far-kid", "far-epic")
    runner = _Boards({repo: here, other: there})
    roots = [repo, other]
    board = beads_mod.Board(
        runner,
        root_for=lambda cwd: next(
            (r for r in roots if cwd and Path(cwd).is_relative_to(r)), None),
    )

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm, board)
        try:
            resp = await client.get(f"/api/beads/far-kid?cwd={repo}", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["root"] == str(other)
            assert [n["id"] for n in doc["hierarchy"]["ancestors"]] == ["far-epic"]
        finally:
            await client.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# bd export is a read (claunch-lrt95.11)
# --------------------------------------------------------------------------- #
def test_an_export_through_board_br_is_a_read(repo, tmp_path):
    """The search corpus reads a whole board with ``export -o <file>``. Through
    the real :meth:`Board.br` that must take the read path: no board lock (an
    export runs 12-18 s on the live board and a write behind it would wait),
    no ``invalidate`` (it would drop the listing cache, and with it the
    store-marker cache of claunch-lrt95.7, so the next poll forks a fresh
    ``list``) and no write hook (the RAG queue and the backup debounce would
    see a write that never happened). An ``update`` beside it is the control:
    the same board, the same hooks, the write path."""
    calls: list = []

    async def fake_run(argv, cwd):
        calls.append(list(argv))
        return 0, "", ""

    board = beads_mod.Board(fake_run, root_for=lambda cwd: repo if cwd else None)
    invalidated: list = []
    real_invalidate = board.invalidate

    def spy(root):
        invalidated.append(root)
        return real_invalidate(root)

    board.invalidate = spy
    hooked: list = []
    board.write_hooks.append(hooked.append)
    out = tmp_path / "rag" / "export" / "corpus-1.jsonl"

    async def run():
        await board.br(repo, ["export", "-o", str(out)])
        assert any("export" in argv for argv in calls), calls
        assert invalidated == [] and hooked == []
        assert str(repo) not in board._locks
        await board.br(repo, ["update", "x-1", "--status", "closed"], actor="s1")
        assert invalidated == [repo] and hooked == [repo]
        assert str(repo) in board._locks

    asyncio.run(run())
