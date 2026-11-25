"""The board host answers comment reads from its own CLI (claunch-6hhbz.3).

``bd serve`` 1.3.4 has no comment-list route and answers an issue with
``comments_omitted: true``. The epic's decision (b) is that the host runs
``bd comments <id> --json`` itself; the client→server dump needs it to merge
comments without duplicating them. These tests pin the three gates the parent
review asked for (th-2a84e9 m-4469fc7a): it is a READ (``allow_boards``, never
``allow_writes``), a local-only board stays refused, and the argv is fixed.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from claude_launcher import beads_db, cli_beads, store
from claude_launcher.daemon import beads as beads_mod
from claude_launcher.daemon import beads_relay


@pytest.fixture()
def board(monkeypatch, tmp_path):
    dbdir = tmp_path / "ws" / ".beads"
    dbdir.mkdir(parents=True)
    db = str(dbdir / "beads.db")
    names = {"shelter-zero": db, beads_db.INBOX_BOARD: db, "closed-board": db}
    monkeypatch.setattr(beads_db, "configured",
                        lambda name, doc=None: names.get(name))
    monkeypatch.setattr(beads_db, "all_configured", lambda doc=None: dict(names))
    calls = []

    def runner(argv, cwd):
        calls.append((argv, cwd))
        return 0, json.dumps([{"id": "c1", "author": "s1", "text": "hi",
                               "created_at": "t"}]), ""
    monkeypatch.setattr(beads_relay, "CLI_RUNNER", runner)
    return {"db": db, "calls": calls, "workspace": str(tmp_path / "ws")}


def _relay(boards, writes=()):
    store.save({"daemon": {"relays": [{
        "id": "relay1", "name": "host", "url": "wss://relay.example/",
        "allow_boards": list(boards), "allow_writes": list(writes),
    }]}})


def test_comments_list_is_a_read_on_the_whitelist():
    assert not beads_relay.is_write("comments.list")
    assert cli_beads.call_policy_operation_reason("comments.list") is None


def test_a_read_only_board_answers_comment_reads(board):
    """``allow_boards`` names it and ``allow_writes`` does not: the read
    goes, because the gate it is judged by is the read gate."""
    _relay(["shelter-zero"], writes=[])
    route = beads_relay.route_for("shelter-zero", operation="comments.list")
    doc = route.request("comments.list", {"id": "sz-1"}, actor="client-m")
    assert doc == {"items": [{"id": "c1", "author": "s1", "text": "hi",
                              "created_at": "t"}]}
    argv, cwd = board["calls"][0]
    assert argv == [cli_beads.BINARY, "--db", board["db"], "comments", "sz-1",
                    "--json"]
    assert cwd == board["workspace"]


def test_a_board_outside_allow_boards_is_refused_before_bd_runs(board):
    _relay(["shelter-zero"])
    with pytest.raises(beads_relay.BoardRouteNotAllowed):
        beads_relay.route_for("closed-board", operation="comments.list")
    assert board["calls"] == []


def test_the_inbox_board_stays_refused_for_comment_reads(board):
    """A hand-edited row naming the local-only inbox does not open it."""
    _relay([beads_db.INBOX_BOARD, "shelter-zero"],
           writes=[beads_db.INBOX_BOARD])
    with pytest.raises(beads_relay.BoardRouteNotAllowed):
        beads_relay.route_for(beads_db.INBOX_BOARD, operation="comments.list")
    assert board["calls"] == []


@pytest.mark.parametrize("payload", [
    {}, {"id": ""}, {"id": "--all"}, {"id": "sz-1", "limit": 5},
])
def test_the_argv_is_fixed_and_a_stray_key_is_refused(board, payload):
    _relay(["shelter-zero"])
    route = beads_relay.route_for("shelter-zero", operation="comments.list")
    with pytest.raises(beads_relay.RelayError):
        route.request("comments.list", payload)
    assert board["calls"] == []


def test_a_failing_bd_is_a_refusal_not_an_empty_answer(board, monkeypatch):
    _relay(["shelter-zero"])
    monkeypatch.setattr(beads_relay, "CLI_RUNNER",
                        lambda argv, cwd: (1, "", "Error: no issue sz-9"))
    route = beads_relay.route_for("shelter-zero", operation="comments.list")
    with pytest.raises(beads_relay.RelayError) as caught:
        route.request("comments.list", {"id": "sz-9"})
    assert "no issue sz-9" in str(caught.value)


def test_the_remote_backend_reads_comments_as_the_local_list_shape():
    """``Board`` parses ``bd comments`` as a bare list; the remote answer is
    unwrapped to the same shape."""
    calls = []

    async def link(machine, path, body):
        calls.append(body)
        return {"items": [{"id": "c1", "text": "hi"}]}

    backend = beads_mod.RemoteBackend("host", "board", transport=link)
    code, out, _ = asyncio.run(backend.run(
        [cli_beads.BINARY, "--db", "/x", "comments", "sz-1", "--json"], "/x"))
    assert code == 0 and json.loads(out) == [{"id": "c1", "text": "hi"}]
    assert calls == [{"op": "comments.list", "payload": {"id": "sz-1"}}]


def test_dep_add_and_create_id_map_onto_bd_serve_bodies():
    backend = beads_mod.RemoteBackend("h", "b")
    op, payload = backend._operation(
        [cli_beads.BINARY, "dep", "add", "sz-1.1", "sz-1", "--type=parent-child"])
    assert (op, payload) == ("dep.add", {"edges": [{
        "issue_id": "sz-1.1", "depends_on_id": "sz-1", "type": "parent-child"}]})
    op, payload = backend._operation(
        [cli_beads.BINARY, "create", "--title=-dash", "--id=sz-1",
         "--status=closed", "--notes=n", "--priority=2"])
    assert op == "create"
    assert payload == {"title": "-dash", "issue_type": "task", "priority": 2,
                       "status": "closed", "id": "sz-1", "notes": "n"}
