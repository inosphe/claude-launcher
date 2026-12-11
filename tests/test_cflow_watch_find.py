"""Finding a cflow2 run by its id (claunch-ovb96).

``cflow_watch.find_runs`` answers which run of this daemon a claunch run id
or a gds6 run id (``run.<id>``) names; the daemon serves it at
``GET /api/cflow-watch/find``, the MCP tool ``run_find`` and the CLI
``claunch cflow2 find`` call that route.
"""

from __future__ import annotations

import asyncio
import json
import textwrap
from types import SimpleNamespace

import pytest

from claude_launcher import cflow_watch, cflow_watch_mcp, cli_cflow2
from claude_launcher.cflow2 import frontend, runtime, store as v2_store
from claude_launcher.daemon import cflow_watch as board_mod

T0 = 1_000_000.0

CHART = """
nodes:
  a: {prompt: 'A task'}
  b: {prompt: 'B task'}
body: {seq: [a, b]}
"""

INPUT_CHART = """
inputs:
  run_id: {type: text}
nodes:
  rest: {prompt: 'wait for gds6'}
  after: {prompt: 'after'}
body: {seq: [rest, after]}
"""


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    for name in ("CLAUNCH_SESSION", "CLAUNCH_SCRATCH", "CLAUNCH_DAEMON",
                 "CLAUNCH_INSTANCE_BASE"):
        monkeypatch.delenv(name, raising=False)


def _start(cwd, scope="kid", chart_text=CHART, name="t", inputs=None, now=T0):
    chart = frontend.compile_text(f"cflow: 2\nname: {name}\n" + textwrap.dedent(chart_text))
    runtime.start(chart, cwd=str(cwd), scope=scope, params={}, caps={}, now=now,
                  inputs=inputs)
    scope = v2_store.qualify(scope)
    return scope, v2_store.RunStore(str(cwd), scope).load_state()["run_id"]


def _report(cwd, scope, text="done here"):
    st = runtime.status(cwd=str(cwd), scope=scope, tick=False)
    instance = st["tasks"][0]["instance"]
    runtime.report(cwd=str(cwd), scope=scope, node=instance, outcome="ok",
                   value={}, text=text, now=T0 + 1)
    return instance


# -- a claunch run id ---------------------------------------------------------

def test_a_run_id_names_the_live_run_with_its_session_and_waiting_node(tmp_path):
    scope, run_id = _start(tmp_path)
    _report(tmp_path, scope)
    answer = cflow_watch.find_runs([str(tmp_path)], run_id)
    assert answer["kind"] == "run_id" and answer["on_this_daemon"] is True
    [row] = answer["matches"]
    assert row["session"] == "kid" and row["scope"] == scope
    assert row["run"] == run_id and row["workflow"] == "t"
    assert row["matched"] == ["run_id"] and row["archived"] is None
    assert [a.split("@")[0] for a in row["active"]] == ["b"]
    assert row["last"]["event"]
    assert "why" not in answer


def test_a_run_id_names_an_archived_run_by_its_directory(tmp_path):
    scope, first = _start(tmp_path)
    v2_store.RunStore(str(tmp_path), scope).archive()
    _, second = _start(tmp_path)
    answer = cflow_watch.find_runs([str(tmp_path)], first)
    [row] = answer["matches"]
    assert row["run"] == first and row["matched"] == ["archive"]
    assert row["archived"] and row["archived"].endswith(first)
    # the live run is not the archived one
    assert second != first


def test_a_partial_run_id_does_not_match_an_archive_copy(tmp_path):
    assert cflow_watch._archive_is("20261211-044139-be2864-1", "20261211-044139-be2864")
    assert not cflow_watch._archive_is("20261211-044139-123456", "20261211-044139")
    assert not cflow_watch._archive_is("20261211-044139-be2864", "20261211-044139")


# -- a gds6 run id ------------------------------------------------------------

def test_a_gds6_id_in_the_inputs_finds_an_out_of_package_run(tmp_path):
    """The case the user saw: 'rest@... waiting' of a gds6-milestone-clerk-v2
    run, a definition outside the package."""
    scope, run_id = _start(tmp_path, scope="clerk", chart_text=INPUT_CHART,
                           name="gds6-milestone-clerk-v2",
                           inputs={"run_id": "run.8e95b82dbe77"})
    answer = cflow_watch.find_runs([str(tmp_path)], "run.8e95b82dbe77")
    assert answer["kind"] == "gds6_run"
    [row] = answer["matches"]
    assert row["workflow"] == "gds6-milestone-clerk-v2" and row["run"] == run_id
    assert "inputs" in row["matched"]
    assert [a.split("@")[0] for a in row["active"]] == ["rest"]


def test_a_gds6_id_in_the_journal_is_found(tmp_path):
    scope, run_id = _start(tmp_path)
    _report(tmp_path, scope, text="submitted to gds6 as run.4f0a11 (queued)")
    answer = cflow_watch.find_runs([str(tmp_path)], "run.4f0a11")
    [row] = answer["matches"]
    assert row["matched"] == ["journal"] and row["run"] == run_id


def test_a_gds6_id_matches_only_a_whole_token(tmp_path):
    scope, _ = _start(tmp_path)
    _report(tmp_path, scope, text="gds6 run.8e95b82dbe77 started")
    assert cflow_watch.find_runs([str(tmp_path)], "run.8e95b8")["matches"] == []
    pattern = cflow_watch.token_pattern("run.8e95b8")
    assert pattern.search("as run.8e95b8.")
    assert pattern.search('"run.8e95b8"')
    assert not pattern.search("run.8e95b8.x")
    assert not pattern.search("xrun.8e95b8")
    assert not pattern.search("run.8e95b8-2")


def test_a_gds6_id_in_an_archived_run_is_found(tmp_path):
    scope, first = _start(tmp_path, chart_text=INPUT_CHART, inputs={"run_id": "run.aa11"})
    v2_store.RunStore(str(tmp_path), scope).archive()
    _start(tmp_path, chart_text=INPUT_CHART, inputs={"run_id": "run.bb22"})
    [row] = cflow_watch.find_runs([str(tmp_path)], "run.aa11")["matches"]
    assert row["run"] == first and row["archived"]


# -- what is not searched -----------------------------------------------------

def test_another_daemons_slot_is_not_read(tmp_path):
    scope, run_id = _start(tmp_path)
    other = v2_store.RunStore(str(tmp_path), "far@relay")
    other.dir.parent.mkdir(parents=True, exist_ok=True)
    import shutil
    shutil.copytree(v2_store.RunStore(str(tmp_path), scope).dir, other.dir)
    answer = cflow_watch.find_runs([str(tmp_path)], run_id)
    assert [row["scope"] for row in answer["matches"]] == [scope]


def test_not_found_says_not_on_this_daemon_and_what_was_searched(tmp_path):
    _start(tmp_path)
    _start(tmp_path, scope="other")
    answer = cflow_watch.find_runs([str(tmp_path), str(tmp_path / "missing")],
                                   "20990101-000000-abcdef")
    assert answer["matches"] == [] and answer["on_this_daemon"] is False
    assert answer["searched"]["dirs"] == 2 and answer["searched"]["scopes"] == 2
    assert answer["why"].startswith(cflow_watch.NOT_HERE)
    assert "2 of 2 directories" in answer["why"] and "2 slots" in answer["why"]


# -- the ceilings -------------------------------------------------------------

def test_the_journal_ceiling_reads_the_tail_and_says_so(tmp_path):
    scope, _ = _start(tmp_path)
    _report(tmp_path, scope, text="early run.cc33 mention")
    _report(tmp_path, scope, text="later")
    total = len(v2_store.RunStore(str(tmp_path), scope).journal_tail(10_000))
    answer = cflow_watch.find_runs([str(tmp_path)], "run.cc33", journal_events=2)
    assert answer["matches"] == []
    assert any("last 2 events" in cut["why"] for cut in answer["truncated"])
    assert "cut short" in answer["why"]
    whole = cflow_watch.find_runs([str(tmp_path)], "run.cc33", journal_events=total)
    assert whole["matches"] and not whole["truncated"]


def test_the_archive_ceiling_reads_the_latest_and_says_so(tmp_path):
    scope, first = _start(tmp_path, chart_text=INPUT_CHART, inputs={"run_id": "run.dd44"})
    v2_store.RunStore(str(tmp_path), scope).archive()
    # a run id starts with its UTC second: later runs sort after earlier ones
    for n in range(2):
        s, _ = _start(tmp_path, chart_text=INPUT_CHART, inputs={"run_id": "run.ee55"},
                      now=T0 + 10 * (n + 1))
        v2_store.RunStore(str(tmp_path), s).archive()
    answer = cflow_watch.find_runs([str(tmp_path)], "run.dd44", archives=2)
    assert answer["matches"] == []
    assert any("1 older archived runs" in cut["why"] for cut in answer["truncated"])
    assert answer["searched"]["archives"] == 2
    # a run id reads every archive's name, past the ceiling
    assert cflow_watch.find_runs([str(tmp_path)], first, archives=0)["matches"]


def test_the_time_budget_stops_and_names_the_skipped_directories(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _, run_id = _start(b)
    answer = cflow_watch.find_runs([str(a), str(b)], run_id, budget=0)
    assert answer["matches"] == [] and answer["searched"]["dirs"] == 0
    [cut] = answer["truncated"]
    assert cut["why"] == "time budget" and cut["skipped_dirs"] == [str(a), str(b)]


# -- the route, the MCP tool, the CLI ----------------------------------------

class _Mgr:
    def __init__(self, sessions):
        self._sessions = sessions

    def get(self, name):
        return next((s for s in self._sessions if s.sdef.name == name), None)

    def list(self):
        return list(self._sessions)

    def descendants(self, name):
        return []


def _session(name, cwd, exited=False):
    return SimpleNamespace(sdef=SimpleNamespace(name=name, cwd=str(cwd), parent=None),
                           exited=exited)


def test_the_board_reads_the_clock_directories_or_the_live_sessions(tmp_path):
    board = board_mod.WatchBoard(_Mgr([_session("kid", tmp_path),
                                       _session("gone", tmp_path / "x", exited=True)]),
                                 mesh=None)
    assert board.find_cwds() == [str(tmp_path)]
    clock = SimpleNamespace(cwds=lambda: [str(tmp_path / "y")])
    assert board.find_cwds(clock) == [str(tmp_path / "y")]


def test_the_route_answers_without_a_session(tmp_path):
    import time

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import api as api_mod
    from claude_launcher.daemon.manager import SessionManager

    _, run_id = _start(tmp_path)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=True)
        app = api_mod.build_app(mgr, "sekrit", started_at=time.monotonic())
        app["cflow_watch"] = board_mod.WatchBoard(_Mgr([_session("kid", tmp_path)]),
                                                  mesh=None)
        app["cflow2_clock"] = None
        client = TestClient(TestServer(app))
        await client.start_server()
        bearer = {"Authorization": "Bearer sekrit"}
        try:
            found = await (await client.get(
                f"/api/cflow-watch/find?q={run_id}", headers=bearer)).json()
            empty = await client.get("/api/cflow-watch/find", headers=bearer)
            unauth = await client.get(f"/api/cflow-watch/find?q={run_id}")
            return found, empty.status, unauth.status
        finally:
            await client.close()

    found, empty, unauth = asyncio.run(run())
    assert [row["run"] for row in found["matches"]] == [run_id]
    assert empty == 400 and unauth == 401


class _Client:
    def __init__(self, answer):
        self.answer = answer
        self.paths = []

    def get(self, path):
        self.paths.append(path)
        return self.answer


def test_the_mcp_tool_needs_no_session(monkeypatch):
    client = _Client({"matches": []})
    monkeypatch.setattr(cflow_watch_mcp.daemon_client, "connect_with_diagnosis",
                        lambda: (client, None))
    assert cflow_watch_mcp.call_tool("run_find", {"id": "run.ab12"}) == {"matches": []}
    assert client.paths == ["/api/cflow-watch/find?q=run.ab12"]
    with pytest.raises(cflow_watch_mcp.CflowWatchMcpError):
        cflow_watch_mcp.call_tool("run_find", {"id": " "})
    assert "run_find" in {t["name"] for t in cflow_watch_mcp.TOOLS}


def _cli(monkeypatch, capsys, answer, *argv):
    client = _Client(answer)
    monkeypatch.setattr("claude_launcher.daemon_client.connect_with_diagnosis",
                        lambda: (client, None) if answer is not None else (None, {}))
    monkeypatch.setattr("claude_launcher.daemon_client.unreachable_reason",
                        lambda why: "no daemon")
    code = cli_cflow2._cmd_find(SimpleNamespace(id=argv[0], json="--json" in argv))
    return code, capsys.readouterr()


def test_the_cli_exit_codes(monkeypatch, capsys):
    row = {"session": "kid", "scope": "kid@main", "cwd": "/w", "run": "r1",
           "workflow": "t", "status": "running", "active": ["b@3"], "current": ["B"],
           "owed": [], "archived": None, "matched": ["run_id"],
           "last": {"ts": "t", "event": "entered", "detail": "node=b"}}
    code, out = _cli(monkeypatch, capsys, {"matches": [row], "searched": {"dirs": 1, "scopes": 1}},
                     "r1")
    assert code == cli_cflow2.FIND_FOUND
    assert "kid  t  run r1" in out.out and "waiting: b@3  (B)" in out.out
    code, out = _cli(monkeypatch, capsys, {"matches": [], "why": "not on this daemon: x"},
                     "r2", "--json")
    assert code == cli_cflow2.FIND_NONE and json.loads(out.out)["matches"] == []
    code, out = _cli(monkeypatch, capsys, None, "r3")
    assert code == cli_cflow2.FIND_ERROR and "no daemon" in out.err
    assert (cli_cflow2.FIND_FOUND, cli_cflow2.FIND_NONE, cli_cflow2.FIND_ERROR) == (0, 1, 2)


# -- a quarantined archive (claunch-ovb96.3) ----------------------------------

def test_a_corrupt_quarantined_archive_is_skipped_and_not_reported(tmp_path):
    scope, first = _start(tmp_path, chart_text=INPUT_CHART, inputs={"run_id": "run.aa11"})
    st = v2_store.RunStore(str(tmp_path), scope)
    st.archive()
    [archived] = cflow_watch._archive_groups(str(tmp_path))[scope]
    quarantined = archived.with_name(archived.name + cflow_watch.QUARANTINE_SUFFIX)
    archived.rename(quarantined)
    (quarantined / "state.json").write_text("{not json", encoding="utf-8")
    assert cflow_watch._archive_groups(str(tmp_path)) == {}
    for query in ("run.aa11", first):
        answer = cflow_watch.find_runs([str(tmp_path)], query)
        assert answer["matches"] == [] and answer["truncated"] == []
        assert answer["searched"]["archives"] == 0


# -- the gds6 CLI call record (claunch-ovb96.3) -------------------------------

def _row(run, session="w2", op="design", ts="2026-12-11T05:00:00Z", **over):
    row = {"ts": ts, "run": run, "session": session, "milestone": "sz-m1",
           "frame": "fr-1" if op == "design" else None, "op": op, "cwd": "/w", "exit": 0}
    row.update(over)
    return json.dumps(row, ensure_ascii=False)


def test_cli_calls_are_grouped_by_session_and_a_cut_line_is_skipped(tmp_path):
    record = tmp_path / "calls.jsonl"
    record.write_text("\n".join([
        _row("run.713a54e3c5ce"),
        _row("run.other"),
        '{"ts": "2026-12-11T05:00:01Z", "run": "run.713a5',   # a write cut short
        _row("run.713a54e3c5ce", op="wait", ts="2026-12-11T05:00:02Z", exit=7),
        _row("run.713a54e3c5ce", session="w3", op="retry"),
    ]) + "\n", encoding="utf-8", newline="")
    answer = cflow_watch.find_runs([], "run.713a54e3c5ce", cli_calls=record)
    w2, w3 = answer["matches"]
    assert (w2["session"], w2["calls"], w2["frame"], w2["milestone"]) == ("w2", 2, "fr-1", "sz-m1")
    assert w2["last"] == {"ts": "2026-12-11T05:00:02Z", "event": "gds6 wait", "detail": "exit 7"}
    assert w2["matched"] == ["gds6-cli"] and w2["run"] is None
    assert w3["session"] == "w3" and answer["truncated"] == []
    assert answer["searched"]["cli_calls"] == 5
    # a token inside another id is not that id; a claunch run id never reads the record
    assert cflow_watch.find_runs([], "run.713a54", cli_calls=record)["matches"] == []
    assert cflow_watch.find_runs([], "20261211-050000-abcdef",
                                 cli_calls=record)["searched"].get("cli_calls") == 0


def test_the_cli_record_is_read_from_its_tail_only_and_says_so(tmp_path, monkeypatch):
    record = tmp_path / "calls.jsonl"
    early = _row("run.early")
    late = _row("run.late")
    record.write_bytes((early + "\n" + late + "\n").encode("utf-8"))
    tail = len(late) + 1 + 5          # the late line and the end of the early one
    read = []
    real_open = open

    def watched(path, mode="r", *a, **kw):
        f = real_open(path, mode, *a, **kw)
        if str(path) == str(record):
            real_read = f.read
            f.read = lambda n=-1: (read.append(n), real_read(n))[1]
        return f

    monkeypatch.setattr("builtins.open", watched)
    answer = cflow_watch.find_runs([], "run.late", cli_calls=record, cli_tail_bytes=tail)
    assert [row["session"] for row in answer["matches"]] == ["w2"]
    assert read and all(0 <= n <= tail + 1 for n in read)
    assert any("last %d bytes" % tail in cut["why"] for cut in answer["truncated"])
    # the cut early line is neither matched nor counted
    assert cflow_watch.find_runs([], "run.early", cli_calls=record,
                                 cli_tail_bytes=tail)["matches"] == []
    # a tail that starts exactly on a line keeps that line
    exact = cflow_watch.find_runs([], "run.late", cli_calls=record, cli_tail_bytes=len(late) + 1)
    assert exact["matches"] and exact["searched"]["cli_calls"] == 1


def test_a_missing_cli_record_adds_nothing(tmp_path):
    answer = cflow_watch.find_runs([], "run.none", cli_calls=tmp_path / "absent.jsonl")
    assert answer["matches"] == [] and answer["truncated"] == []
    assert "gds6 CLI call record" in answer["why"]


def test_the_cli_prints_a_gds6_cli_match(monkeypatch, capsys):
    row = {"session": "w2", "scope": None, "cwd": "/w", "run": None, "matched": ["gds6-cli"],
           "gds6_run": "run.713a", "milestone": "sz-m1", "frame": "fr-1", "calls": 2,
           "last": {"ts": "t", "event": "gds6 wait", "detail": "exit 7"}}
    code, out = _cli(monkeypatch, capsys, {"matches": [row], "searched": {"dirs": 0, "scopes": 0},
                                           "truncated": [{"cli_calls": "/d/c.jsonl", "why": "w"}]},
                     "run.713a")
    assert code == cli_cflow2.FIND_FOUND
    assert "w2  gds6 CLI  run run.713a  calls 2  (matched: gds6-cli)" in out.out
    assert "milestone: sz-m1  frame: fr-1" in out.out and "gds6 wait exit 7" in out.out
    assert "truncated: /d/c.jsonl w" in out.out
