"""milestone worker commands on a board ``beads.remote`` hosts elsewhere
(claunch-oyrb6.1).

``milestone.CliBoard`` reaches the board through ``claunch beads``; since
claunch-o6vb1 that command sends every call on a remote board to this
machine's daemon (``POST /api/beads/remote/run``), which carries it over the
relay. These tests run the worker side of that chain end to end, in
process:

    cli_milestone verb -> CliBoard -> cli_beads.run -> run_remote
      -> (daemon) RemoteBackend -> (host) BoardRoute.request -> FakeBoard

and pin three things the plan agreed on with the parent session
(th-d9ca78):

- every argv ``CliBoard`` composes has a relay form, read from CliBoard
  itself rather than from a hand-kept list (s2);
- the worker verbs (outside record and --check, request, verify, the board
  reads publish / worktree / build start from) work there and the local
  ``bd`` never runs (s3);
- a write's author on the host is the machine the host admitted the call
  from; the caller's session name does not reach the host (s3a, by design of
  ``beads_relay._with_actor``; follow-up claunch-oyrb6.9);
- a daemon or relay that cannot be reached ends the verb with an error that
  names the board, the host and the next step, and nothing is written to the
  local board in its place (s3b).
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json

import pytest

from claude_launcher import beads_db, cli_beads, cli_milestone, daemon_client, milestone
from claude_launcher.daemon import beads as beads_mod

from test_beads_relay_cli_ops import _FakeHost, _relay
from test_milestone import NAME, FakeBoard, milestone_board  # noqa: F401
from test_milestone_verify import HEAD, merged_board

WORKER = "w-remote-1"
HOST = "host-m"


# --------------------------------------------------------------------------- #
# s2: every CliBoard argv has a relay form
# --------------------------------------------------------------------------- #

class _Recorder(milestone.CliBoard):
    """CliBoard that records the argv of each method and answers plausibly."""

    def __init__(self):
        super().__init__(".")
        self.argvs: list = []

    def run(self, args):
        self.argvs.append(list(args))
        if args[0] == "create":
            return {"id": "sz-9"}
        if args[0] == "show":
            return [{"id": a} for a in args[1:] if not a.startswith("-")]
        return []


def _cliboard_argvs():
    b = _Recorder()
    b.list_label("spec:x")
    b.show("sz-1")
    b.show_many(["sz-1", "sz-2"])
    b.ready("sz-e")
    b.update("sz-1", "--status", "in_progress")
    b.update("sz-1", "--add-label", "x")
    b.update("sz-1", "--assignee", "w1")
    b.comment("sz-1", "text")
    b.close("sz-1", "done")
    b.defer("sz-1")
    b.create("T", parent="sz-e", labels=["a", "b"], description="d")
    b.dep_add("sz-2", "sz-1")
    b.dep_add("sz-2", "sz-1", kind="supersedes")
    b.dep_remove("sz-2", "sz-1")
    b.reopen("sz-1")
    return b.argvs


class _AnyHost:
    """A host that answers every operation; records what it was asked."""

    def __init__(self):
        self.ops: list = []

    async def __call__(self, machine, path, body):
        self.ops.append(body["op"])
        if body["op"] == "list":
            return {"items": [{"id": "a", "labels": ["spec:x"]}]}
        if body["op"] == "create":
            return {"id": "sz-9"}
        return {"items": []}


def test_every_argv_cliboard_composes_has_a_relay_form():
    argvs = _cliboard_argvs()
    assert len(argvs) == 15
    refused = []
    for argv in argvs:
        host = _AnyHost()
        be = beads_mod.RemoteBackend(HOST, "sz", transport=host)
        try:
            code, _, err = asyncio.run(be.run(["bd", *argv, "--json"], "."))
            assert code == 0, err
            assert host.ops, f"{argv} answered without asking the host"
        except beads_mod.RemoteUnsupported as exc:
            refused.append((argv, str(exc)))
    assert refused == []


# --------------------------------------------------------------------------- #
# s3: the chain, from the verb to the host
# --------------------------------------------------------------------------- #

class _RecordingHost(_FakeHost):
    """``_FakeHost`` that also keeps each operation's payload as the host
    route handed it to bd serve (after actor stamping)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.seen: list = []

    def _http(self, op, p):
        self.seen.append((op, dict(p)))
        return super()._http(op, p)


class _Daemon:
    """This machine's daemon as the command line sees it: ``POST
    /api/beads/remote/run`` judged as the route does (the call policy on the
    remote transport), then run through ``RemoteBackend`` with the caller's
    actor in the argv, as ``Board.br`` composes it."""

    def __init__(self, backend):
        self.backend = backend
        self.posts: list = []

    def post(self, path, body=None, **kw):
        assert path == "/api/beads/remote/run"
        self.posts.append(body)
        args = list(body["args"])
        refused = cli_beads.call_policy_reason(args, transport="remote", door="shell")
        if refused is not None:
            raise daemon_client.DaemonClientError(f"403: {refused}")
        lead = ["--actor", body["actor"]] if body.get("actor") else []
        try:
            code, out, err = asyncio.run(self.backend.run(["bd", *lead, *args, "--json"], "."))
        except cli_beads.BeadsError as exc:
            raise daemon_client.DaemonClientError(f"502: {exc}") from None
        assert code == 0, err
        return {"ok": True, "data": json.loads(out) if out.strip() else None}


def _in_process_run(self, args):
    """``CliBoard.run`` without the subprocess: the same ``claunch beads``
    entry point (``cli_beads.run``), its stdout read as CliBoard reads it."""
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            code = cli_beads.run([*args, "--json"], cwd=self.cwd)
    except cli_beads.BeadsError as exc:
        raise milestone.MilestoneError(f"claunch beads {args[0]} failed: {exc}") from None
    if code != 0:
        raise milestone.MilestoneError(f"claunch beads {args[0]} failed: exit {code}")
    text = buf.getvalue()
    return json.loads(text) if text.strip() else None


@pytest.fixture
def remote(monkeypatch, tmp_path):
    """A worker checkout whose board ``sz`` beads.remote sends to ``host-m``.

    The checkout keeps a local ``.beads`` of its own (the shelter-zero-2
    shape, claunch-h4w6m) so that a fall back to it would be visible."""
    root = tmp_path / "wt"
    (root / ".beads").mkdir(parents=True)
    (root / ".beads" / "beads.db").write_bytes(b"local")
    ref = beads_db.BoardRef(name="sz", db=str(root / ".beads" / "beads.db"),
                            root=str(root), workspace="sz", configured=True)
    monkeypatch.setattr(cli_beads, "resolve", lambda cwd=None: ref)
    monkeypatch.setattr(beads_db, "remote_host",
                        lambda name, doc=None: HOST if name == "sz" else None)
    launched: list = []
    real_run = cli_beads.subprocess.run

    def no_bd(cmd, *a, **kw):
        # cli_beads.subprocess is the subprocess module: git (repo_root)
        # passes through, bd is recorded and refused
        exe = str(list(cmd)[0]).replace("\\", "/").rsplit("/", 1)[-1].lower()
        if exe.removesuffix(".exe") not in ("bd", "br"):
            return real_run(cmd, *a, **kw)
        launched.append(list(cmd))
        raise AssertionError(f"bd ran on this machine: {cmd}")

    monkeypatch.setattr(cli_beads.subprocess, "run", no_bd)
    monkeypatch.setattr(cli_beads.shutil, "which", lambda name: r"C:\bin\bd.exe")
    monkeypatch.setenv(cli_beads.SESSION_ENV, WORKER)
    monkeypatch.setattr(milestone.CliBoard, "run", _in_process_run)

    state = {"fb": None, "host": None, "daemon": None}

    def use(fb):
        fb.actor = "client-m"   # the host stamps the admitted machine
        host = _RecordingHost(fb, monkeypatch, str(tmp_path / "host" / ".beads" / "beads.db"))
        _relay(writes=["sz"])
        monkeypatch.setattr(beads_db, "configured",
                            lambda name, doc=None: host.route.db if name == "sz" else None)
        daemon = _Daemon(beads_mod.RemoteBackend(HOST, "sz", transport=host.link))
        monkeypatch.setattr(daemon_client, "connect_with_diagnosis",
                            lambda **kw: (daemon, {}))
        state.update(fb=fb, host=host, daemon=daemon)
        return fb, host, daemon

    monkeypatch.chdir(root)
    return {"root": root, "launched": launched, "use": use, "state": state}


def _cli(*argv):
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers())
    args = p.parse_args(["milestone", *argv])
    return args.func(args)


def test_outside_records_on_the_host_and_check_reads_it_back(remote, capsys):
    fb, host, daemon = remote["use"](milestone_board())
    fb.rows["s1"]["assignee"] = WORKER
    fb.rows["s1"]["status"] = "in_progress"
    assert _cli("outside", "--spec", NAME, "s1", "--paths", "Docs/x.md",
                "--reason", "needs the doc", "--excluded", "none", "--json") == 0
    assert fb.rows["s1"]["comments"][-1].startswith(f"{milestone.OUTSIDE}: Docs/x.md")
    _cli("outside", "--spec", NAME, "s1", "--check", "--json")
    assert remote["launched"] == []
    assert daemon.posts and all(p["root"] == str(remote["root"]) for p in daemon.posts)
    assert (remote["root"] / ".beads" / "beads.db").read_bytes() == b"local"


def test_request_open_and_list_cross_the_relay(remote, capsys):
    fb, host, daemon = remote["use"](milestone_board())
    assert _cli("request", "open", "--spec", NAME, "--text", "add a menu",
                "--thread", "th-1", "--json") == 0
    capsys.readouterr()
    assert _cli("request", "list", "--spec", NAME, "--json") == 0
    rows = json.loads(capsys.readouterr().out)["requests"]
    assert len(rows) == 1 and rows[0]["state"]
    assert remote["launched"] == []


def test_verify_record_writes_the_play_check_on_the_host(remote, capsys):
    fb, host, daemon = remote["use"](merged_board())
    assert _cli("verify", "list", "--spec", NAME, "--json") == 0
    item = json.loads(capsys.readouterr().out)["items"][0]["id"]
    assert _cli("verify", "record", item, "--spec", NAME, "--result", "passed",
                "--head", HEAD, "--evidence", "green", "--json") == 0
    assert fb.rows["s1"]["comments"][-1].startswith(f"PLAY VERIFIED @ {HEAD}: {item}")
    assert remote["launched"] == []


def test_the_board_reads_publish_worktree_and_build_start_from(remote):
    """publish, worktree and build run git and the build in this machine's
    checkout; what they read from the board is the epic and its planner
    (and worktree the landing mode). Those reads cross the relay."""
    fb, host, daemon = remote["use"](milestone_board())
    board = cli_milestone._board(argparse.Namespace(board=None))
    epic = milestone.find_epic(board, NAME)
    assert epic["id"] == "E"
    assert milestone.planner_of(board, epic["id"])
    milestone.fix_landing_mode(board, NAME)
    assert remote["launched"] == [] and daemon.posts


def test_a_remote_board_reads_the_whole_board_by_one_export(remote):
    """claunch-xd5bn: the Fleet status reads a large milestone by one export
    (``_Snapshot.load_board``, claunch-nczcp). On a board beads.remote hosts
    the export crosses the relay as ONE ``export.rows`` trip: the host
    exports into its own temporary file, the bytes come back, and the
    command line writes them to CliBoard's ``-o`` file here -- no show
    bundle follows, and the checkout's own copy is never read."""
    fb, host, daemon = remote["use"](milestone_board())
    board = cli_milestone._board(argparse.Namespace(board=None))
    snap = milestone._snapshot(board)
    assert snap.load_board() is True
    assert milestone.find_epic(snap, NAME)["id"] == "E"
    assert [r["id"] for r in milestone.scope_rows(snap, NAME)] == ["s1", "s2", "s3"]
    assert host.trips == ["export.rows"] and host.exports == 1
    assert all(p["args"][:2] == ["export", "-o"] for p in daemon.posts)
    assert remote["launched"] == []
    assert (remote["root"] / ".beads" / "beads.db").read_bytes() == b"local"


def _scope_reads_without_export(remote):
    fb, host, daemon = remote["state"]["fb"], remote["state"]["host"], remote["state"]["daemon"]
    board = cli_milestone._board(argparse.Namespace(board=None))
    snap = milestone._snapshot(board)
    assert snap.load_board() is False
    assert milestone.find_epic(snap, NAME)["id"] == "E"
    assert [r["id"] for r in milestone.scope_rows(snap, NAME)] == ["s1", "s2", "s3"]
    assert "show.many" in host.trips, host.trips
    assert remote["launched"] == []
    assert (remote["root"] / ".beads" / "beads.db").read_bytes() == b"local"


def test_an_old_host_falls_back_to_the_show_bundles(remote, monkeypatch):
    """A host on code before claunch-xd5bn refuses ``export.rows`` by name.
    The snapshot says it could not load the board and reads the scopes by
    show bundles over the relay, as before."""
    fb, host, daemon = remote["use"](milestone_board())
    real = cli_beads.call_policy_operation_reason
    monkeypatch.setattr(
        cli_beads, "call_policy_operation_reason",
        lambda op: (f"{op!r} is not one of the board operations claunch calls (18 allowed)"
                    if op == "export.rows" else real(op)))
    _scope_reads_without_export(remote)
    assert host.exports == 0


@pytest.mark.parametrize("failure", ["timed out after 30s", "answer over the relay's limit"])
def test_a_failed_export_trip_falls_back_to_the_show_bundles(remote, failure):
    """An export answer that does not arrive (the relay's 30 s, a size the
    relay server refuses) ends that one call; the snapshot reads by show
    bundles and the scopes come out the same."""
    fb, host, daemon = remote["use"](milestone_board())
    link = host.link

    async def failing(machine, path, body):
        if body["op"] == "export.rows":
            host.trips.append(body["op"])
            raise RuntimeError(f"relay: {failure}")
        return await link(machine, path, body)
    daemon.backend._transport = failing
    _scope_reads_without_export(remote)


# --------------------------------------------------------------------------- #
# s3a: who a remote write is recorded as
# --------------------------------------------------------------------------- #

def test_a_remote_writes_author_is_the_admitted_machine_not_the_session(remote):
    """The session's name goes to this machine's daemon and stops there: the
    host stamps the machine it admitted the call from (``_with_actor``), so a
    caller cannot choose the name and two sessions of one machine are not
    told apart on the host (claunch-oyrb6.9)."""
    fb, host, daemon = remote["use"](milestone_board())
    _cli("outside", "--spec", NAME, "s1", "--paths", "Docs/x.md",
         "--reason", "r", "--excluded", "none", "--by", WORKER)
    assert {p["actor"] for p in daemon.posts} == {WORKER}
    ((op, payload),) = [s for s in host.seen if s[0] == "comment.add"]
    assert payload["author"] == "client-m"
    assert WORKER not in json.dumps(host.seen).replace(f"(by {WORKER})", "")
    # milestone's own record of who wrote it is the comment text (--by)
    assert fb.rows["s1"]["comments"][-1].endswith(f"(by {WORKER})")


# --------------------------------------------------------------------------- #
# s3b: no route, no write -- and the error says what to do
# --------------------------------------------------------------------------- #

def _assert_names_the_way_out(text):
    assert "'sz'" in text and HOST in text
    assert "local board is not used" in text
    assert "Next:" in text and "retry" in text


def test_an_unreachable_daemon_ends_the_verb_and_nothing_is_written_locally(
        remote, monkeypatch, capsys):
    fb, host, daemon = remote["use"](milestone_board())
    monkeypatch.setattr(daemon_client, "connect_with_diagnosis",
                        lambda **kw: (None, {"state": daemon_client.NOT_RUNNING}))
    before = [list(r.get("comments", [])) for r in fb.rows.values()]
    code = _cli("outside", "--spec", NAME, "s1", "--paths", "Docs/x.md",
                "--reason", "r", "--excluded", "none")
    err = capsys.readouterr().err
    assert code != 0
    _assert_names_the_way_out(err)
    assert remote["launched"] == []
    assert (remote["root"] / ".beads" / "beads.db").read_bytes() == b"local"
    assert [list(r.get("comments", [])) for r in fb.rows.values()] == before


def test_a_broken_relay_ends_the_verb_with_the_host_and_the_next_step(remote, capsys):
    fb, host, daemon = remote["use"](milestone_board())

    async def down(machine, path, body):
        raise beads_mod.RemoteUnavailable(f"no link to {machine}")

    daemon.backend = beads_mod.RemoteBackend(HOST, "sz", transport=down)
    code = _cli("request", "list", "--spec", NAME)
    err = capsys.readouterr().err
    assert code != 0
    _assert_names_the_way_out(err)
    assert f"no link to {HOST}" in err
    assert remote["launched"] == []


# --------------------------------------------------------------------------- #
# s4: a host with only a local board is unchanged
# --------------------------------------------------------------------------- #
#: The board calls the scheduler on shelter-zero-2 makes today (the REVIEW
#: INPUT comment on claunch-oyrb6.1): the argvs behind ``milestone state``,
#: ``assign``, ``hold`` / ``--release``, ``fail --retract`` and ``integrate``
#: (CliBoard), and the ``claunch beads`` calls it makes by hand.
SCHED_ARGVS = [
    *_cliboard_argvs(),
    ["create", "follow-up", "--type", "task", "--parent", "sz-e", "--json"],
    ["dep", "add", "sz-2", "sz-1"],
    ["update", "sz-1", "--add-label", "milestone:hold"],
    ["comments", "add", "sz-1", "HOLD: asked the user"],
    ["comments", "sz-1"],
]


@pytest.fixture
def local_only(monkeypatch, tmp_path):
    root = tmp_path / "sched"
    (root / ".beads").mkdir(parents=True)
    (root / ".beads" / "beads.db").write_bytes(b"")
    ref = beads_db.BoardRef(name="sz", db=str(root / ".beads" / "beads.db"),
                            root=str(root), workspace="sz", configured=True)
    monkeypatch.setattr(cli_beads, "resolve", lambda cwd=None: ref)
    monkeypatch.setattr(beads_db, "remote_host", lambda name, doc=None: None)
    launched: list = []
    real_run = cli_beads.subprocess.run

    def bd(cmd, *a, **kw):
        if str(list(cmd)[0]) == "git":
            return real_run(cmd, *a, **kw)
        launched.append(list(cmd))
        return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(cli_beads.subprocess, "run", bd)
    monkeypatch.setattr(cli_beads.shutil, "which", lambda name: r"C:\bin\bd.exe")

    def no_daemon(**kw):
        raise AssertionError("a local board call reached for the daemon")

    monkeypatch.setattr(daemon_client, "connect_with_diagnosis", no_daemon)
    monkeypatch.setenv(cli_beads.SESSION_ENV, "shelter-zero-2-sched")
    return {"root": root, "launched": launched}


@pytest.mark.parametrize("args", SCHED_ARGVS, ids=lambda a: " ".join(a)[:40])
def test_a_local_board_call_runs_bd_here_as_before(local_only, args):
    assert cli_beads.run(list(args), cwd=str(local_only["root"])) == 0
    assert local_only["launched"], "bd did not run"
    last = local_only["launched"][-1]
    assert last[1:3] == ["--db", str(local_only["root"] / ".beads" / "beads.db")]
    assert last[3:5] == ["--actor", "shelter-zero-2-sched"]
    assert last[5:] == list(args)
