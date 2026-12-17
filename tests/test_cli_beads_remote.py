"""claunch-o6vb1: ``claunch beads`` follows ``beads.remote`` as the daemon does.

A board the setting sends to another machine is reached through this
machine's daemon (``POST /api/beads/remote/run``, the relay), never through
the local ``.beads`` -- the split that left two boards named shelter-zero-2
(claunch-h4w6m) came from the command line opening the local database while
the daemon read the remote one.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import beads_db, cli_beads, daemon_client
from claude_launcher.daemon import api


class _Client:
    """The daemon, as the command line sees it: records each POST."""

    def __init__(self, data=None, error=None):
        self.posts: list = []
        self.data = data if data is not None else [{"id": "sz-1", "status": "open"}]
        self.error = error

    def post(self, path, body=None, **kw):
        self.posts.append((path, body))
        if self.error:
            raise daemon_client.DaemonClientError(self.error)
        return {"ok": True, "data": self.data}


@pytest.fixture
def remote_board(tmp_path, monkeypatch):
    """A directory holding its own board whose name beads.remote sends to
    ``other-host``; bd itself must never run."""
    root = tmp_path / "sz"
    (root / ".beads").mkdir(parents=True)
    (root / ".beads" / "beads.db").write_bytes(b"local")
    ref = beads_db.BoardRef(name="sz", db=str(root / ".beads" / "beads.db"),
                            root=str(root), workspace="sz", configured=True)
    monkeypatch.setattr(cli_beads, "resolve", lambda cwd=None: ref)
    monkeypatch.setattr(beads_db, "remote_host",
                        lambda name, doc=None: "other-host" if name == "sz" else None)
    launched: list = []

    def no_bd(cmd, **kw):
        launched.append(list(cmd))
        return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(cli_beads.subprocess, "run", no_bd)
    monkeypatch.setattr(cli_beads.shutil, "which", lambda name: r"C:\bin\bd.exe")
    client = _Client()
    monkeypatch.setattr(daemon_client, "connect_with_diagnosis", lambda **kw: (client, {}))
    monkeypatch.delenv(cli_beads.SESSION_ENV, raising=False)
    return {"root": root, "ref": ref, "client": client, "launched": launched}


@pytest.mark.parametrize("args", [
    ["show", "sz-1", "--json"],
    ["create", "new work", "--type", "task", "--json"],
    ["update", "sz-1", "--status", "in_progress", "--json"],
])
def test_a_remote_board_is_reached_through_the_daemon_and_the_local_db_is_untouched(
        remote_board, args, capsys):
    before = (remote_board["root"] / ".beads" / "beads.db").read_bytes()
    assert cli_beads.run(list(args), cwd=str(remote_board["root"])) == 0
    assert remote_board["launched"] == [], "bd ran against the local board"
    ((path, body),) = remote_board["client"].posts
    assert path == "/api/beads/remote/run"
    assert body["root"] == str(remote_board["root"])
    assert body["args"] == [a for a in args if a != "--json"]
    assert (remote_board["root"] / ".beads" / "beads.db").read_bytes() == before
    assert json.loads(capsys.readouterr().out) == remote_board["client"].data


D09_CREATE = ["create", "좀비 상태 정의 표와 상태별 눈 색", "--parent", "sz-5tq", "-p", "2",
              "--description", "## 목표\n공백 든  설명"]


def test_the_command_line_sends_each_argv_word_whole_with_its_description(remote_board):
    """claunch-1p62i: the client side keeps the argv boundary -- a spaced
    Korean title and the ``--description`` value are one list item each."""
    cli_beads.run(list(D09_CREATE), cwd=str(remote_board["root"]))
    ((_, body),) = remote_board["client"].posts
    assert body["args"] == D09_CREATE


def test_the_route_hands_the_argv_list_to_the_board_unchanged(tmp_path):
    board = _Board("other-host")

    async def scenario(client):
        r = await client.post("/api/beads/remote/run", json={
            "root": str(tmp_path), "args": D09_CREATE, "actor": "w2"})
        assert r.status == 200
    _route(board, scenario)
    assert board.calls == [(str(tmp_path), D09_CREATE, "w2")]


def test_the_callers_actor_goes_with_the_remote_call(remote_board, monkeypatch):
    """The actor reaches this machine's daemon. The board host does not take
    it: its relay records the machine it admitted the call from
    (``beads_relay._with_actor``; tests/test_milestone_remote_board.py,
    claunch-oyrb6.9)."""
    monkeypatch.setenv(cli_beads.SESSION_ENV, "w2")
    cli_beads.run(["update", "sz-1", "--assignee", ""], cwd=str(remote_board["root"]))
    cli_beads.run(["--actor", "lead", "update", "sz-1", "--status", "open"],
                  cwd=str(remote_board["root"]))
    (_, first), (_, second) = remote_board["client"].posts
    assert first["actor"] == "w2"
    assert second["actor"] == "lead" and "--actor" not in second["args"]


def test_an_unreachable_daemon_is_an_error_not_the_local_board(remote_board, monkeypatch, capsys):
    monkeypatch.setattr(daemon_client, "connect_with_diagnosis",
                        lambda **kw: (None, {"state": "not-running"}))
    monkeypatch.setattr(daemon_client, "unreachable_reason", lambda why: "not running")
    with pytest.raises(cli_beads.BeadsError, match="local board is not used"):
        cli_beads.run(["show", "sz-1"], cwd=str(remote_board["root"]))
    assert remote_board["launched"] == []


def test_a_relay_refusal_is_an_error(remote_board):
    remote_board["client"].error = "relay: no link to other-host"
    with pytest.raises(cli_beads.BeadsError, match="no link to other-host"):
        cli_beads.run(["show", "sz-1"], cwd=str(remote_board["root"]))
    assert remote_board["launched"] == []


def test_where_names_the_remote_host_and_the_unused_local_database(remote_board, capsys):
    assert cli_beads.run(["where"], cwd=str(remote_board["root"])) == 0
    out = capsys.readouterr()
    assert "remote: other-host (beads.remote)" in out.out
    assert "not used" in out.out
    assert "the local one is not used" in out.err  # the shared warning
    assert remote_board["client"].posts == [] and remote_board["launched"] == []


@pytest.mark.parametrize("verb, refusal", [
    # only the one export shape has a remote form (claunch-xd5bn)
    ("export", "allowed only as `export -o <file>`"),
    # not on the board call allow list at all: refused before any routing
    ("import", "board call policy"),
    ("doctor", "board call policy"),
])
def test_a_database_file_verb_is_refused_on_a_remote_board(remote_board, verb, refusal):
    with pytest.raises(cli_beads.BeadsError, match=refusal):
        cli_beads.run([verb], cwd=str(remote_board["root"]))
    assert remote_board["launched"] == [] and remote_board["client"].posts == []


def test_a_remote_export_writes_the_hosts_bytes_to_the_path_here(remote_board, tmp_path):
    """claunch-xd5bn: ``export -o <file>`` on a remote board goes to the
    daemon in the shape a local export takes (the same call policy passed
    it), and the bytes the host answered are written to ``<file>`` on THIS
    machine. The local database is not read."""
    from claude_launcher import file_carry
    rows = '{"id":"sz-1","title":"한글"}\n{"id":"sz-2"}\n'.encode("utf-8")
    remote_board["client"].data = file_carry.pack(rows)
    out = tmp_path / "got.jsonl"
    assert cli_beads.run(["export", "-o", str(out), "--json"],
                         cwd=str(remote_board["root"])) == 0
    assert out.read_bytes() == rows
    ((path, body),) = remote_board["client"].posts
    assert body["args"] == ["export", "-o", str(out)]
    assert remote_board["launched"] == []


@pytest.mark.parametrize("args", [["export", "-o", "x.jsonl", "--all"],
                                  ["export", "--include-memories", "-o", "x.jsonl"]])
def test_a_remote_export_passes_the_same_call_policy_as_a_local_one(remote_board, args):
    with pytest.raises(cli_beads.BeadsError, match="board call policy"):
        cli_beads.run(list(args), cwd=str(remote_board["root"]))
    assert remote_board["client"].posts == [] and remote_board["launched"] == []


def test_a_remote_export_answer_that_does_not_match_writes_nothing(remote_board, tmp_path):
    from claude_launcher import file_carry
    doc = file_carry.pack(b"one\ntwo\n")
    doc["content"] = "one\n"
    remote_board["client"].data = doc
    out = tmp_path / "got.jsonl"
    with pytest.raises(cli_beads.BeadsError, match="Nothing was written"):
        cli_beads.run(["export", "-o", str(out)], cwd=str(remote_board["root"]))
    assert not out.exists()


def test_local_reads_this_machines_copy_and_refuses_a_write(remote_board):
    """Moving the local board to the host starts from its export."""
    assert cli_beads.run(["--local", "export", "-o", "out.jsonl"],
                         cwd=str(remote_board["root"])) == 0
    assert remote_board["client"].posts == []
    assert remote_board["launched"] and remote_board["launched"][-1][-3:] == [
        "export", "-o", "out.jsonl"]
    with pytest.raises(cli_beads.BeadsError, match="reads only"):
        cli_beads.run(["--local", "update", "sz-1", "--status", "open"],
                      cwd=str(remote_board["root"]))


@pytest.mark.parametrize("args, local, rest", [
    (["--local", "export"], True, ["export"]),
    (["--json", "--local", "list"], True, ["--json", "list"]),
    (["--actor", "s1", "--local", "show", "sz-1"], True, ["--actor", "s1", "show", "sz-1"]),
    # from the subcommand on, the word is the subcommand's
    (["comments", "add", "sz-1", "--local"], False, ["comments", "add", "sz-1", "--local"]),
    (["create", "--local", "--type", "task"], False, ["create", "--local", "--type", "task"]),
    (["--", "--local"], False, ["--", "--local"]),
    (["comments", "add", "sz-1", "--", "--local"], False,
     ["comments", "add", "sz-1", "--", "--local"]),
])
def test_local_is_read_only_before_the_subcommand(args, local, rest):
    assert cli_beads.take_local_flag(args) == (local, rest)


def test_a_local_word_after_the_subcommand_reaches_bd_on_a_host_without_remote(
        remote_board, monkeypatch):
    """i1: with no beads.remote the argv bd receives is what was typed --
    a comment body that is exactly ``--local`` (after ``--``, as the
    flag-shaped-text check asks) included."""
    monkeypatch.setattr(beads_db, "remote_host", lambda name, doc=None: None)
    assert cli_beads.run(["comments", "add", "sz-1", "--", "--local"],
                         cwd=str(remote_board["root"])) == 0
    assert remote_board["client"].posts == []
    assert remote_board["launched"][-1][-2:] == ["--", "--local"]


def test_a_local_word_after_the_subcommand_is_sent_to_the_remote_board(remote_board):
    assert cli_beads.run(["comments", "add", "sz-1", "--local"],
                         cwd=str(remote_board["root"])) == 0
    assert remote_board["launched"] == []
    ((_, body),) = remote_board["client"].posts
    assert body["args"] == ["comments", "add", "sz-1", "--local"]


# --------------------------------------------------------------------------- #
# the daemon's half: POST /api/beads/remote/run
# --------------------------------------------------------------------------- #

class _Board:
    def __init__(self, remote):
        self.remote = remote
        self.calls: list = []

    def ref_for(self, root):
        return beads_db.BoardRef(name="sz", db=str(Path(root) / ".beads" / "beads.db"),
                                 root=str(root), workspace="sz", configured=True)

    def _remote_for(self, name):
        return self.remote

    async def br(self, root, args, *, actor=None):
        self.calls.append((str(root), list(args), actor))
        return [{"id": "sz-1"}]


def _route(board, scenario):
    async def go():
        app = web.Application()
        app["beads"] = board
        app.router.add_post("/api/beads/remote/run", api.h_beads_remote_run)
        async with TestClient(TestServer(app)) as client:
            await scenario(client)
    asyncio.run(go())


def test_the_route_runs_a_remote_board_call_as_the_callers_actor(tmp_path):
    board = _Board("other-host")

    async def scenario(client):
        r = await client.post("/api/beads/remote/run", json={
            "root": str(tmp_path), "args": ["show", "sz-1"], "actor": "w2"})
        assert r.status == 200
        body = await r.json()
        assert body["data"] == [{"id": "sz-1"}] and body["machine"] == "other-host"
    _route(board, scenario)
    assert board.calls == [(str(tmp_path), ["show", "sz-1"], "w2")]


def test_the_route_refuses_a_local_board_and_a_policy_refused_call(tmp_path):
    async def local(client):
        r = await client.post("/api/beads/remote/run", json={
            "root": str(tmp_path), "args": ["show", "sz-1"]})
        assert r.status == 400 and "not remote" in (await r.json())["error"]
    board = _Board(None)
    _route(board, local)
    assert board.calls == []

    async def refused(client):
        r = await client.post("/api/beads/remote/run", json={
            "root": str(tmp_path), "args": ["delete", "sz-1", "--force"]})
        assert r.status == 403
    board = _Board("other-host")
    _route(board, refused)
    assert board.calls == []


class _Clock:
    """``time`` as ``cli_beads`` sees it: sleeping advances the clock, and
    each sleep is recorded."""

    def __init__(self):
        self.now = 0.0
        self.sleeps: list = []

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


def _looks(monkeypatch, states, clock, *, client):
    """``connect_with_diagnosis`` answering ``states`` in turn (the last one
    repeats); each look costs the 3s observation it stands for."""
    seen: list = []

    def connect(**kw):
        state = states[min(len(seen), len(states) - 1)]
        seen.append(state)
        clock.now += 3.0
        if state == daemon_client.SERVING:
            return client, {"state": state}
        return None, {"state": state, "pid": 7, "probes": 3, "budget": 3.0}

    monkeypatch.setattr(daemon_client, "connect_with_diagnosis", connect)
    monkeypatch.setattr(cli_beads, "time", clock)
    return seen


def test_an_unresponsive_daemon_is_looked_at_again_before_the_call_fails(
        remote_board, monkeypatch, capsys):
    """claunch-apdqo: one 3s observation of a busy daemon failed two milestone
    integrates. Nothing was sent yet, so the connect is tried again."""
    clock = _Clock()
    seen = _looks(monkeypatch, [daemon_client.UNRESPONSIVE, daemon_client.UNRESPONSIVE,
                                daemon_client.SERVING], clock, client=remote_board["client"])
    assert cli_beads.run(["update", "sz-1", "--status", "open"],
                         cwd=str(remote_board["root"])) == 0
    assert len(seen) == 3
    assert clock.sleeps == list(cli_beads.REMOTE_RECONNECT_BACKOFF[:2])
    assert len(remote_board["client"].posts) == 1, "the call was sent more than once"


def test_an_absent_daemon_fails_at_once(remote_board, monkeypatch):
    clock = _Clock()
    seen = _looks(monkeypatch, [daemon_client.NOT_RUNNING], clock,
                  client=remote_board["client"])
    with pytest.raises(cli_beads.BeadsError, match="daemon is not running") as err:
        cli_beads.run(["show", "sz-1"], cwd=str(remote_board["root"]))
    assert len(seen) == 1 and clock.sleeps == []
    assert "connect tried" not in str(err.value)


def test_a_daemon_that_stays_unresponsive_fails_once_the_budget_is_spent(
        remote_board, monkeypatch):
    clock = _Clock()
    seen = _looks(monkeypatch, [daemon_client.UNRESPONSIVE], clock,
                  client=remote_board["client"])
    with pytest.raises(cli_beads.BeadsError, match="daemon did not answer") as err:
        cli_beads.run(["show", "sz-1"], cwd=str(remote_board["root"]))
    assert clock.now <= cli_beads.REMOTE_RECONNECT_BUDGET + 3.0
    assert f"connect tried {len(seen)} times" in str(err.value)
    assert len(seen) > 1
    assert remote_board["client"].posts == [] and remote_board["launched"] == []


def test_a_call_that_failed_after_it_was_sent_is_not_retried(remote_board, monkeypatch):
    """The POST may have written on the host; only the connect is retried."""
    clock = _Clock()
    remote_board["client"].error = "timed out"
    _looks(monkeypatch, [daemon_client.SERVING], clock, client=remote_board["client"])
    with pytest.raises(cli_beads.BeadsError, match="timed out"):
        cli_beads.run(["update", "sz-1", "--status", "open"], cwd=str(remote_board["root"]))
    assert len(remote_board["client"].posts) == 1 and clock.sleeps == []
