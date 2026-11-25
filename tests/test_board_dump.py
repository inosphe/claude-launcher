"""The client→server board dump (claunch-6hhbz.3).

The fake boards below answer the argv :class:`Board` sends the way bd 1.3.4
answered it in an isolated measurement (claunch-6hhbz.3 MEASURED comment):
``create`` takes ``status`` (closed included) and refuses an id outside the
board's prefix; an assignee transfer away from a live ``in_progress`` owner is
refused without ``--force``; a status change from another actor is not.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from claude_launcher import cli_beads
from claude_launcher.daemon import beads as beads_mod
from claude_launcher.daemon import board_dump


def _issue(iid, **kw):
    row = {"id": iid, "title": kw.pop("title", iid), "status": "open",
           "priority": 2, "issue_type": "task"}
    row.update(kw)
    return row


def _flagval(args, name):
    for word in args:
        if word.startswith(name + "="):
            return word.split("=", 1)[1]
    return None


class FakeBoardStore:
    """One board's rows, comments and edges, answering claunch's argv."""

    def __init__(self, prefix, rows=(), comments=None, edges=()):
        self.prefix = prefix
        self.rows = {r["id"]: dict(r) for r in rows}
        self.comments = {k: list(v) for k, v in (comments or {}).items()}
        self.edges = set(edges)
        self.writes = []
        self.rev = {i: 1 for i in self.rows}

    def _full(self, iid):
        row = dict(self.rows[iid])
        row["dependencies"] = [{"issue_id": a, "depends_on_id": b, "type": t}
                               for a, b, t in sorted(self.edges) if a == iid]
        row["comment_count"] = len(self.comments.get(iid, []))
        row["revision"] = str(self.rev.get(iid, 1))
        return row

    def answer(self, args):
        verb = args[0]
        if verb == "list":
            return [self._full(i) for i in sorted(self.rows)]
        if verb == "show":
            return [self._full(i) for i in args[1:] if i in self.rows]
        if verb == "comments" and args[1] != "add":
            return list(self.comments.get(args[1], []))
        self.writes.append(list(args))
        if verb == "create":
            iid = _flagval(args, "--id")
            if board_dump.prefix_of(iid) != self.prefix:
                raise cli_beads.BeadsError(
                    "bd serve answered 400: `id` is outside this workspace's "
                    "configured issue prefix; send `force_id_prefix`")
            labels = _flagval(args, "--labels")
            self.rows[iid] = _issue(
                iid, title=_flagval(args, "--title"),
                status=_flagval(args, "--status") or "open",
                priority=int(_flagval(args, "--priority") or 0),
                issue_type=_flagval(args, "--type"),
                description=_flagval(args, "--description") or "",
                assignee=_flagval(args, "--assignee") or "",
                labels=labels.split(",") if labels else [])
            self.rev[iid] = 1
            return self.rows[iid]
        if verb == "update":
            iid = args[1]
            row = self.rows[iid]
            new_assignee = _flagval(args, "--assignee")
            if (new_assignee is not None and row.get("status") == "in_progress"
                    and row.get("assignee") and new_assignee != row["assignee"]
                    and "--force" not in args):
                raise cli_beads.BeadsError(
                    "bd serve answered 409: already_claimed")
            for f in ("title", "description", "status", "assignee", "notes"):
                v = _flagval(args, "--" + f)
                if v is not None:
                    row[f] = v
            if _flagval(args, "--priority") is not None:
                row["priority"] = int(_flagval(args, "--priority"))
            add = _flagval(args, "--add-label")
            drop = _flagval(args, "--remove-label")
            labels = set(row.get("labels") or [])
            labels |= set(add.split(",")) if add else set()
            labels -= set(drop.split(",")) if drop else set()
            row["labels"] = sorted(labels)
            self.rev[iid] += 1
            return {"changed": True}
        if verb == "dep" and args[1] == "add":
            self.edges.add((args[2], args[3], _flagval(args, "--type")))
            return {"added": []}
        if verb == "comments" and args[1] == "add":
            self.comments.setdefault(args[2], []).append(
                {"author": "client-machine", "text": args[3]})
            return {"id": "c"}
        raise AssertionError(f"unexpected argv {args}")


class FakeBoard:
    """Stands in for :class:`Board`: ``br_local`` reads the client, ``br``
    talks to the server -- the only two doors board_dump uses."""

    def __init__(self, client, server):
        self.client, self.server = client, server

    async def br_local(self, root, args):
        assert beads_mod._reads_only(args), args
        return self.client.answer(args)

    async def br(self, root, args, **_):
        # The call policy, as Board.br applies it: a refused verb raises
        # before anything reaches the store.
        refused = cli_beads.call_policy_reason(args, "remote")
        if refused is not None:
            raise cli_beads.call_policy_refusal(refused)
        return self.server.answer(args)


ROOT = Path("/ws/sz")


def _run(coro):
    return asyncio.run(coro)


def _boards():
    client = FakeBoardStore("sz", rows=[
        _issue("sz-new", title="only on client", labels=["a"],
               description="body", assignee="s1"),
        _issue("sz-done", title="closed on client", status="closed",
               assignee="s2"),
        _issue("sz-same", title="same both"),
        _issue("sz-diff", title="client title", priority=1),
        _issue("sz-wip", title="client wip", status="open", assignee="s3"),
        _issue("zz-foreign", title="other prefix"),
        _issue("sz-new.1", title="child of new"),
    ], comments={
        "sz-same": [{"author": "s1", "text": "kept", "created_at": "t1"},
                    {"author": "s1", "text": "fresh", "created_at": "t2"}],
        "sz-diff": [{"author": "s4", "text": "note", "created_at": "t3"}],
    }, edges={("sz-new.1", "sz-new", "parent-child"),
              ("sz-same", "sz-gone", "blocks"),
              ("sz-diff", "sz-same", "blocks")})
    server = FakeBoardStore("sz", rows=[
        _issue("sz-same", title="same both"),
        _issue("sz-diff", title="server title", priority=3),
        _issue("sz-wip", title="server wip", status="in_progress",
               assignee="s99"),
        _issue("sz-other", title="server only"),
    ], comments={
        "sz-same": [{"author": "x", "text": "[dumped from client: s1 @ t1]\nkept"}],
    })
    return client, server


# --------------------------------------------------------------------------- #
# classification
# --------------------------------------------------------------------------- #
def test_preview_sorts_every_local_issue_into_one_kind_and_writes_nothing():
    client, server = _boards()
    doc = _run(board_dump.preview(FakeBoard(client, server), ROOT))
    kinds = {i["id"]: i["kind"] for i in doc["items"]}
    assert kinds == {
        "sz-new": "missing", "sz-done": "missing", "sz-new.1": "missing",
        "sz-same": "same", "sz-diff": "conflict", "sz-wip": "conflict",
        "zz-foreign": "excluded",
    }
    assert doc["counts"] == {"missing": 3, "same": 1, "conflict": 2,
                             "excluded": 1}
    assert server.writes == [] and client.writes == []


def test_a_conflict_carries_the_differing_fields_side_by_side():
    client, server = _boards()
    doc = _run(board_dump.preview(FakeBoard(client, server), ROOT))
    diff = {i["id"]: i for i in doc["items"]}["sz-diff"]["diff"]
    assert diff == [
        {"field": "title", "client": "client title", "server": "server title"},
        {"field": "priority", "client": 1, "server": 3},
    ]


def test_absent_and_empty_fields_are_the_same_content():
    assert board_dump.field_diff({"title": "t", "labels": None},
                                 {"title": "t ", "assignee": ""}) == []


def test_a_different_prefix_is_never_the_same_issue():
    """User decision 1: same id AND same prefix. ``zz-foreign`` would be
    created on an ``sz`` board only with force_id_prefix, which is not sent."""
    client, server = _boards()
    doc = _run(board_dump.preview(FakeBoard(client, server), ROOT))
    foreign = {i["id"]: i for i in doc["items"]}["zz-foreign"]
    assert foreign["kind"] == "excluded" and "prefix" in foreign["reason"]


def test_an_in_progress_server_copy_held_by_someone_is_protected():
    client, server = _boards()
    doc = _run(board_dump.preview(FakeBoard(client, server), ROOT))
    items = {i["id"]: i for i in doc["items"]}
    assert items["sz-wip"]["protected"] is True
    assert items["sz-diff"]["protected"] is False


def test_parents_come_before_children():
    client, server = _boards()
    doc = _run(board_dump.preview(FakeBoard(client, server), ROOT))
    order = [i["id"] for i in doc["items"]]
    assert order.index("sz-new") < order.index("sz-new.1")


# --------------------------------------------------------------------------- #
# merge rules: comments and edges, in every kind
# --------------------------------------------------------------------------- #
def test_a_comment_already_dumped_is_not_sent_again():
    """The server holds ``kept`` with the dump header from an earlier run;
    the body without the header is what is compared."""
    client, server = _boards()
    doc = _run(board_dump.preview(FakeBoard(client, server), ROOT))
    same = {i["id"]: i for i in doc["items"]}["sz-same"]
    assert same["comments_to_add"] == ["[dumped from client: s1 @ t2]\nfresh"]


def test_an_edge_whose_far_end_is_nowhere_is_skipped_with_its_reason():
    client, server = _boards()
    doc = _run(board_dump.preview(FakeBoard(client, server), ROOT))
    same = {i["id"]: i for i in doc["items"]}["sz-same"]
    assert same["edges_to_add"] == []
    assert same["edges_skipped"][0]["edge"] == ["sz-same", "sz-gone", "blocks"]


def test_use_server_still_merges_comments_and_edges():
    """User decision 2 reads as merging in every branch: 「use server」 keeps
    the server's FIELDS and nothing else (parent review m-e0a0f786)."""
    client, server = _boards()
    out = _run(board_dump.apply(FakeBoard(client, server), ROOT,
                                {"sz-diff": "server", "sz-wip": "server"}, {}))
    assert server.rows["sz-diff"]["title"] == "server title"
    assert ("sz-diff", "sz-same", "blocks") in server.edges
    assert [c["text"] for c in server.comments["sz-diff"]] == [
        "[dumped from client: s4 @ t3]\nnote"]
    res = {r["id"]: r for r in out["results"]}["sz-diff"]
    assert res["done"] == ["edge", "comment"]


# --------------------------------------------------------------------------- #
# apply
# --------------------------------------------------------------------------- #
def test_a_missing_issue_is_created_with_its_id_and_status_closed_included():
    client, server = _boards()
    _run(board_dump.apply(FakeBoard(client, server), ROOT, {}, {}))
    assert server.rows["sz-done"]["status"] == "closed"
    assert server.rows["sz-done"]["assignee"] == "s2"
    assert server.rows["sz-new"]["labels"] == ["a"]
    assert ("sz-new.1", "sz-new", "parent-child") in server.edges
    creates = [w for w in server.writes if w[0] == "create"]
    # one create per issue, and no close: the status rides on the create
    assert not [w for w in server.writes if w[0] == "close"]
    assert all(_flagval(w, "--priority") is not None for w in creates)


def test_use_client_makes_the_server_fields_the_clients():
    client, server = _boards()
    out = _run(board_dump.apply(FakeBoard(client, server), ROOT,
                                {"sz-diff": "client"}, {"sz-diff": "1"}))
    assert server.rows["sz-diff"]["title"] == "client title"
    assert server.rows["sz-diff"]["priority"] == 1
    res = {r["id"]: r for r in out["results"]}["sz-diff"]
    assert res["done"][0] == "update" and res["failed"] is None


def test_bulk_use_client_skips_a_protected_row():
    """「모두 use client」 sends ``client`` for every conflict; the protected
    one is not in ``force`` and is skipped, so a live claim is not cut."""
    client, server = _boards()
    out = _run(board_dump.apply(FakeBoard(client, server), ROOT,
                                {"sz-diff": "client", "sz-wip": "client"}, {}))
    res = {r["id"]: r for r in out["results"]}
    assert "in progress under s99" in res["sz-wip"]["skipped"]
    assert server.rows["sz-wip"]["assignee"] == "s99"
    assert not [w for w in server.writes if w[:2] == ["update", "sz-wip"]]


def test_a_protected_row_picked_by_itself_is_written_with_force():
    client, server = _boards()
    out = _run(board_dump.apply(FakeBoard(client, server), ROOT,
                                {"sz-wip": "client"}, {}, force=["sz-wip"]))
    assert server.rows["sz-wip"]["assignee"] == "s3"
    assert server.rows["sz-wip"]["status"] == "open"
    upd = [w for w in server.writes if w[:2] == ["update", "sz-wip"]][0]
    assert "--force" in upd
    assert {r["id"]: r for r in out["results"]}["sz-wip"]["failed"] is None


def test_a_conflict_without_a_choice_is_skipped():
    client, server = _boards()
    out = _run(board_dump.apply(FakeBoard(client, server), ROOT, {}, {}))
    res = {r["id"]: r for r in out["results"]}
    assert res["sz-diff"]["skipped"].startswith("no choice")
    assert server.rows["sz-diff"]["title"] == "server title"


def test_a_server_change_after_the_preview_skips_that_issue():
    client, server = _boards()
    out = _run(board_dump.apply(FakeBoard(client, server), ROOT,
                                {"sz-diff": "client"}, {"sz-diff": "0"}))
    res = {r["id"]: r for r in out["results"]}["sz-diff"]
    assert "changed on the server" in res["skipped"]
    assert server.rows["sz-diff"]["title"] == "server title"


def test_a_failure_stops_that_issue_only_and_is_reported():
    """Partial failure: one create refused, the others land, the refused
    one's child edge is skipped because its far end was not created."""
    client, server = _boards()
    real = server.answer

    def answer(args):
        if args[0] == "create" and _flagval(args, "--id") == "sz-new":
            raise cli_beads.BeadsError("remote: refused by policy")
        return real(args)
    server.answer = answer
    out = _run(board_dump.apply(FakeBoard(client, server), ROOT, {}, {}))
    res = {r["id"]: r for r in out["results"]}
    assert res["sz-new"]["failed"] == "create"
    assert "refused" in res["sz-new"]["error"]
    assert "sz-done" in server.rows
    assert res["sz-new.1"]["done"] == ["create"]
    assert res["sz-new.1"]["edges_skipped"][0]["reason"] == "sz-new was not created"
    assert out["tally"]["failed"] == 1


def test_running_the_dump_twice_writes_nothing_the_second_time():
    client, server = _boards()
    choices = {"sz-diff": "client", "sz-wip": "server"}
    _run(board_dump.apply(FakeBoard(client, server), ROOT, choices, {}))
    before = len(server.writes)
    doc = _run(board_dump.preview(FakeBoard(client, server), ROOT))
    _run(board_dump.apply(FakeBoard(client, server), ROOT, choices, {}))
    assert len(server.writes) == before
    assert doc["counts"]["missing"] == 0


def test_the_local_board_is_never_written():
    """User decision 3: the local board is left as it is."""
    client, server = _boards()
    _run(board_dump.apply(FakeBoard(client, server), ROOT,
                          {"sz-diff": "client"}, {}))
    assert client.writes == []


def test_a_host_without_comment_reads_sends_no_comment_for_existing_issues():
    """An older host refuses ``comments.list``: the dump goes on and says so,
    and sends no comment it could not check for a duplicate."""
    client, server = _boards()
    real = server.answer

    def answer(args):
        if args[0] == "comments" and args[1] != "add":
            raise cli_beads.BeadsError("remote: refused by policy")
        return real(args)
    server.answer = answer
    doc = _run(board_dump.preview(FakeBoard(client, server), ROOT))
    assert doc["comments_supported"] is False
    same = {i["id"]: i for i in doc["items"]}["sz-same"]
    assert same["comments_to_add"] == [] and same["comments_unknown"] is True


# --------------------------------------------------------------------------- #
# the doors: whitelist, and the local copy read-only
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("argv", [["delete", "sz-1"], ["sweep"],
                                  ["config", "set", "k", "v"]])
def test_a_verb_outside_the_whitelist_never_reaches_the_server(argv):
    client, server = _boards()
    with pytest.raises(cli_beads.BeadsError):
        _run(FakeBoard(client, server).br(ROOT, argv))
    assert server.writes == []


def test_the_real_board_refuses_a_write_through_the_local_door(tmp_path):
    board = beads_mod.Board(runner=lambda argv, cwd: None)
    with pytest.raises(cli_beads.BeadsError) as caught:
        _run(board.br_local(tmp_path, ["create", "x"]))
    assert "never written" in str(caught.value)


def test_update_argv_binds_every_value_with_equals():
    """A value that starts with a dash must arrive as a value."""
    item = {"id": "sz-1",
            "client": board_dump.normalize({"title": "--x", "labels": ["a"]}),
            "server": board_dump.normalize({"title": "y", "labels": ["b"]})}
    argv = board_dump.update_argv(item, force=False)
    assert argv == ["update", "sz-1", "--title=--x", "--add-label=a",
                    "--remove-label=b"]
    op, payload = beads_mod.RemoteBackend("h", "b")._operation(
        [cli_beads.BINARY, *argv])
    assert payload["patch"]["title"] == "--x"
