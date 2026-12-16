"""The milestone commands' board calls cross the relay (claunch-9t9bt).

``milestone.CliBoard`` reads every scope with ``show <ids>
--include-dependents --brief-deps --include-comments`` and asks a fixed
``ready --parent`` query; ``bd serve`` 1.3.4 has neither (its get answers
``comments_omitted``) and has no dependency-remove route. The board host
answers those three from its own ``bd`` (``beads_relay.CLI_OPERATIONS``):

- ``show.many`` -- up to ``SHOW_MANY_MAX`` ids, issues and comments in ONE
  round trip, so a scope read costs a round trip per hundred scopes rather
  than two per scope;
- ``ready.parent`` -- ``milestone.ready_args`` word for word;
- ``dep.remove`` -- a write: ``allow_writes`` gates it and the actor
  ``_with_actor`` stamps reaches bd as ``--actor``.

The end-to-end tests run ``milestone.state`` and ``milestone.integrate``
through the real client mapping (``RemoteBackend``) and the real host route
(``BoardRoute.request``, its gates and argv), over an in-memory board.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest

from claude_launcher import beads_db, cli_beads, file_carry, milestone, store
from claude_launcher.daemon import beads as beads_mod
from claude_launcher.daemon import beads_relay, relay_wire

from test_milestone import (  # noqa: F401  (fixtures: repo, bd_board, _built_bd_board)
    BOTH_PASS, NAME, FakeBoard, _built_bd_board, _integrate, bd_board, milestone_board,
    needs_bd, repo,
)


# --------------------------------------------------------------------------- #
# the host: argv, keys, caps, gates
# --------------------------------------------------------------------------- #

@pytest.fixture()
def host(monkeypatch, tmp_path):
    """One board ``sz`` on this host; ``runs`` records each bd argv."""
    dbdir = tmp_path / "ws" / ".beads"
    dbdir.mkdir(parents=True)
    db = str(dbdir / "beads.db")
    monkeypatch.setattr(beads_db, "configured",
                        lambda name, doc=None: db if name == "sz" else None)
    monkeypatch.setattr(beads_db, "all_configured", lambda doc=None: {"sz": db})
    runs: list = []
    answer = {"out": "[]"}

    def runner(argv, cwd):
        runs.append(list(argv))
        return 0, answer["out"], ""
    monkeypatch.setattr(beads_relay, "CLI_RUNNER", runner)
    return {"db": db, "runs": runs, "answer": answer}


def _relay(writes=()):
    store.save({"daemon": {"relays": [{
        "id": "relay1", "name": "host", "url": "wss://relay.example/",
        "allow_boards": ["sz"], "allow_writes": list(writes),
    }]}})


def test_the_new_operations_pass_the_board_call_policy():
    for op in ("show.many", "ready.parent", "dep.remove", "export.rows"):
        assert cli_beads.call_policy_operation_reason(op) is None, op
        assert op in beads_relay.CLI_OPERATIONS
    assert not beads_relay.is_write("export.rows")
    assert not beads_relay.is_write("show.many")
    assert not beads_relay.is_write("ready.parent")
    assert beads_relay.is_write("dep.remove")


def test_show_many_runs_one_fixed_show_with_folded_ids(host):
    _relay()
    route = beads_relay.route_for("sz", operation="show.many")
    host["answer"]["out"] = json.dumps([{"id": "sz-1", "comments": []}])
    doc = route.request("show.many", {"ids": ["sz-1", "sz-2", "sz-1"]}, actor="client-m")
    assert doc == {"items": [{"id": "sz-1", "comments": []}]}
    (argv,) = host["runs"]
    assert argv == [cli_beads.BINARY, "--db", host["db"], "show", "sz-1", "sz-2",
                    *beads_relay.SHOW_MANY_FLAGS, "--json"]


@pytest.mark.parametrize("payload, said", [
    ({"ids": ["sz-1", "--db=x"]}, "not an issue id"),
    ({"ids": ["sz-1", ""]}, "not an issue id"),
    ({"ids": []}, "non-empty"),
    ({"ids": "sz-1"}, "non-empty"),
    ({"ids": ["sz-1"], "flags": ["--all"]}, "carries no key flags"),
    ({"ids": [f"sz-{i}" for i in range(101)]}, r"at most 100 ids \(101 given\)"),
])
def test_show_many_refuses_what_is_not_a_list_of_ids(host, payload, said):
    _relay()
    route = beads_relay.route_for("sz", operation="show.many")
    with pytest.raises(beads_relay.RelayError, match=said):
        route.request("show.many", payload)
    assert host["runs"] == []


def test_the_cap_is_counted_after_repeated_ids_are_folded(host):
    _relay()
    route = beads_relay.route_for("sz", operation="show.many")
    ids = [f"sz-{i}" for i in range(100)] + ["sz-0"]
    route.request("show.many", {"ids": ids})
    assert len([w for w in host["runs"][0] if w.startswith("sz-")]) == 100


def test_ready_parent_is_milestone_ready_args_word_for_word(host):
    _relay()
    route = beads_relay.route_for("sz", operation="ready.parent")
    route.request("ready.parent", {"parent": "sz-e"})
    argv = host["runs"][0]
    assert argv[3:-1] == milestone.ready_args("sz-e")
    with pytest.raises(beads_relay.RelayError, match="needs an issue 'parent'"):
        route.request("ready.parent", {"parent": "--all"})
    with pytest.raises(beads_relay.RelayError, match="carries no key sort"):
        route.request("ready.parent", {"parent": "sz-e", "sort": "oldest"})
    assert len(host["runs"]) == 1


@pytest.mark.parametrize("limit", [5, 100, True, "0", None])
def test_ready_parent_takes_every_row_only(host, limit):
    """claunch-thulc: ``limit`` is 0 or absent, and the argv asks bd for every
    row either way; a cut of any size is refused rather than run."""
    _relay()
    route = beads_relay.route_for("sz", operation="ready.parent")
    route.request("ready.parent", {"parent": "sz-e", "limit": 0})
    assert host["runs"][0][-3:-1] == ["--limit", "0"]
    with pytest.raises(beads_relay.RelayError, match="takes limit 0"):
        route.request("ready.parent", {"parent": "sz-e", "limit": limit})
    assert len(host["runs"]) == 1


def test_dep_remove_is_a_write_gated_by_allow_writes(host):
    _relay(writes=())
    with pytest.raises(beads_relay.RelayError):
        beads_relay.route_for("sz", operation="dep.remove")
    assert host["runs"] == []


def test_dep_remove_carries_the_stamped_actor_into_bds_history(host):
    """The actor is the one ``_with_actor`` stamped (the admitted machine),
    and it overwrites any the caller put in the payload."""
    _relay(writes=["sz"])
    route = beads_relay.route_for("sz", operation="dep.remove")
    route.request("dep.remove", {"issue": "sz-2", "depends_on": "sz-1",
                                 "actor": "someone-else"}, actor="client-m")
    assert host["runs"][0] == [cli_beads.BINARY, "--db", host["db"], "--actor", "client-m",
                               "dep", "remove", "sz-2", "sz-1", "--json"]
    with pytest.raises(beads_relay.RelayError, match="needs an issue 'depends_on'"):
        route.request("dep.remove", {"issue": "sz-2", "depends_on": "-f"}, actor="client-m")


def test_the_actor_is_stamped_in_one_place(monkeypatch, host):
    """Every write -- the bd serve ones and the CLI one -- goes through
    ``_with_actor``; changing the attribution rule is changing that function."""
    _relay(writes=["sz"])
    seen = []
    real = beads_relay._with_actor

    def spy(operation, payload, actor):
        seen.append(operation)
        return real(operation, payload, actor)
    monkeypatch.setattr(beads_relay, "_with_actor", spy)
    route = beads_relay.route_for("sz", operation="dep.remove")
    route.request("dep.remove", {"issue": "a", "depends_on": "b"}, actor="m")
    assert seen == ["dep.remove"]


# --------------------------------------------------------------------------- #
# bd 1.3.4's real answer to the fixed show argv
# --------------------------------------------------------------------------- #

@needs_bd
def test_the_host_show_carries_comments_on_a_real_board(bd_board, monkeypatch):
    """bd serve's get answers ``comments_omitted``; the host's ``bd show``
    with the fixed flags answers the comments, and a repeated id once.
    The runner drops ``--db`` because the copied board is found from its
    directory (``tests/_bd_template.py``); the rest is the host's argv."""
    path, (epic, scope, grand) = bd_board

    def real(argv, cwd):
        words = list(argv[3:])
        proc = subprocess.run(["bd", *words], cwd=str(path), capture_output=True,
                              text=True, encoding="utf-8", timeout=120,
                              env={**os.environ, "BD_NON_INTERACTIVE": "1"})
        return proc.returncode, proc.stdout, proc.stderr
    monkeypatch.setattr(beads_relay, "CLI_RUNNER", real)
    route = beads_relay.BoardRoute(board="sz", db=str(path / ".beads" / "beads.db"))
    doc = route.request("show.many", {"ids": [epic, scope, epic]})
    rows = {r["id"]: r for r in doc["items"]}
    assert list(rows) == [epic, scope] and len(doc["items"]) == 2
    assert [c["text"] for c in rows[epic]["comments"]] == ["MILESTONE NOTE: on the epic"]
    assert scope in [d["id"] for d in rows[epic]["dependents"]]
    ready = route.request("ready.parent", {"parent": epic})["items"]
    assert scope in [r["id"] for r in ready]


# --------------------------------------------------------------------------- #
# export.rows (claunch-xd5bn): the whole board, its bytes in the answer
# --------------------------------------------------------------------------- #

EXPORT = ('{"_type":"issue","id":"sz-1","title":"\ud55c\uae00"}\n'
          '{"_type":"issue","id":"sz-2"}\n')


def _export_runner(host, content=EXPORT, code=0):
    def runner(argv, cwd):
        host["runs"].append(list(argv))
        if code == 0:
            with open(argv[argv.index("-o") + 1], "w", encoding="utf-8", newline="") as fh:
                fh.write(content)
        return code, "", "no such board" if code else ""
    return runner


def test_export_rows_runs_one_fixed_export_into_a_host_file(host, monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path / "scratch"))
    (tmp_path / "scratch").mkdir()
    monkeypatch.setattr(beads_relay, "CLI_RUNNER", _export_runner(host))
    _relay()
    route = beads_relay.route_for("sz", operation="export.rows")
    doc = route.request("export.rows", {}, actor="client-m")
    assert file_carry.unpack(doc).decode("utf-8") == EXPORT
    ((argv),) = host["runs"]
    out = argv[5]
    assert argv == [cli_beads.BINARY, "--db", host["db"], "export", "-o", out, "--json"]
    assert out.startswith(str(tmp_path / "scratch")) and not os.path.exists(out)


def test_export_rows_takes_no_key_from_the_caller(host, monkeypatch):
    monkeypatch.setattr(beads_relay, "CLI_RUNNER", _export_runner(host))
    _relay()
    route = beads_relay.route_for("sz", operation="export.rows")
    for payload in ({"path": "C:/elsewhere.jsonl"}, {"flags": ["--all"]}):
        with pytest.raises(beads_relay.RelayError, match="carries no key"):
            route.request("export.rows", payload)
    assert host["runs"] == []


@pytest.mark.parametrize("content, code, said", [
    ("", 0, "wrote no rows"),
    (EXPORT, 2, "answered 2: no such board"),
    ("x" * 9, 0, "over the 8-byte limit"),
])
def test_export_rows_refuses_what_it_cannot_carry_whole(host, monkeypatch, content, code, said):
    monkeypatch.setattr(file_carry, "MAX_BYTES", 8)
    monkeypatch.setattr(beads_relay, "CLI_RUNNER", _export_runner(host, content, code))
    _relay()
    route = beads_relay.route_for("sz", operation="export.rows")
    with pytest.raises(beads_relay.RelayError, match=said):
        route.request("export.rows", {})


# --------------------------------------------------------------------------- #
# the client: mapping, chunking, an old host
# --------------------------------------------------------------------------- #

def _backend(answer):
    calls = []

    async def link(machine, path, body):
        calls.append(body)
        return answer(body)
    return beads_mod.RemoteBackend("host-m", "sz", transport=link), calls


def test_a_227_scope_read_is_three_round_trips():
    ids = [f"sz-{i}" for i in range(227)]
    be, calls = _backend(lambda body: {"items": [
        {"id": i, "comments": []} for i in body["payload"]["ids"]]})
    code, out, _ = asyncio.run(be.run(
        ["bd", "show", *ids, *milestone.CliBoard.SHOW_FLAGS, "--json"], "."))
    assert [r["id"] for r in json.loads(out)] == ids
    assert [c["op"] for c in calls] == ["show.many"] * 3
    assert [len(c["payload"]["ids"]) for c in calls] == [100, 100, 27]


@pytest.mark.parametrize("rest", [["-o", "C:/mine.jsonl"], ["--output", "mine.jsonl"],
                                  ["--output=mine.jsonl"]])
def test_export_maps_to_export_rows_and_the_path_stays_here(rest):
    packed = file_carry.pack(EXPORT.encode("utf-8"))
    be, calls = _backend(lambda body: packed)
    code, out, _ = asyncio.run(be.run(["bd", "export", *rest, "--json"], "."))
    assert calls == [{"op": "export.rows", "payload": {}}]
    assert json.loads(out) == packed


@pytest.mark.parametrize("rest", [[], ["-o"], ["-o", "x", "--all"], ["--all", "-o", "x"],
                                  ["-o", "--include-memories"]])
def test_an_export_shape_the_host_does_not_run_is_refused(rest):
    be, calls = _backend(lambda body: {})
    with pytest.raises(beads_mod.RemoteUnsupported):
        asyncio.run(be.run(["bd", "export", *rest], "."))
    assert calls == []


def test_an_old_host_refusing_export_rows_says_it_must_be_upgraded():
    def answer(body):
        raise RuntimeError("refused: 'export.rows': 'export.rows' is not one of the board "
                           "operations claunch calls (19 allowed)")
    be, calls = _backend(answer)
    with pytest.raises(beads_mod.RemoteUnavailable, match="must be upgraded"):
        asyncio.run(be.run(["bd", "export", "-o", "x.jsonl"], "."))
    assert [c["op"] for c in calls] == ["export.rows"]


def test_a_large_answer_crosses_the_relay_in_frames():
    """100 issues with 20 KB of comments each is ~2 MB: more than one relay
    frame (``relay_wire.MAX_STREAM_DATA``), and the buffered reader joins
    every frame (``relay_uplink._PeerStream``, no total cap)."""
    big = "가" * 7000  # 21 KB of UTF-8
    rows = [{"id": f"sz-{i}", "comments": [{"text": big}]} for i in range(100)]
    body = json.dumps({"items": rows}, ensure_ascii=False).encode("utf-8")
    frames = relay_wire.iter_stream_data(b"r" * 16, 7, body)
    assert len(frames) > 30
    joined = b"".join(relay_wire.decode_payload(f[relay_wire.HEADER_LEN:]).data
                      for f in frames)
    assert joined == body
    be, _ = _backend(lambda b: json.loads(joined))
    code, out, _ = asyncio.run(be.run(
        ["bd", "show", *[r["id"] for r in rows], *milestone.CliBoard.SHOW_FLAGS], "."))
    assert len(json.loads(out)) == 100


@pytest.mark.parametrize("argv, op, payload", [
    (["defer", "sz-1"], "update", {"id": "sz-1", "patch": {"status": "deferred"}}),
    (["dep", "add", "sz-2", "sz-1", "-t", "blocks"], "dep.add",
     {"edges": [{"issue_id": "sz-2", "depends_on_id": "sz-1", "type": "blocks"}]}),
    (["dep", "remove", "sz-2", "sz-1"], "dep.remove",
     {"issue": "sz-2", "depends_on": "sz-1"}),
    (milestone.ready_args("sz-e"), "ready.parent", {"parent": "sz-e", "limit": 0}),
])
def test_the_milestone_argv_maps_to_one_operation(argv, op, payload):
    be, calls = _backend(lambda body: {"items": []})
    asyncio.run(be.run(["bd", *argv, "--json"], "."))
    assert calls == [{"op": op, "payload": payload}]


@pytest.mark.parametrize("argv", [
    ["show", "sz-1", "--include-comments"],          # not the fixed flag set
    ["ready", "--parent", "sz-e", "--sort", "oldest"],
    # the fixed query before claunch-thulc: bd's default limit cut it at 100
    ["ready", "--parent", "sz-e", "--unassigned", "--type", "task", "--sort", "priority"],
    ["ready", "--parent", "sz-e", "--unassigned", "--type", "task", "--sort", "priority",
     "--limit", "5"],
    ["ready", "--parent", "--x", "--unassigned", "--type", "task", "--sort", "priority"],
    ["defer", "sz-1", "--until", "tomorrow"],
])
def test_a_shape_the_host_does_not_run_is_refused(argv):
    be, calls = _backend(lambda body: {"items": []})
    with pytest.raises(beads_mod.RemoteUnsupported):
        asyncio.run(be.run(["bd", *argv], "."))
    assert calls == []


@pytest.mark.parametrize("refusal", [
    "'show.many': 'show.many' is not one of the board operations claunch calls (16 allowed)",
    "the board relay does not carry the 'show.many' operation (it carries: get, list)",
])
def test_an_old_host_says_it_must_be_upgraded(refusal):
    """No per-issue fallback: an old host's refusal names the host and the
    upgrade, and no ``get`` follows."""
    def answer(body):
        raise RuntimeError(f"refused: {refusal}")
    be, calls = _backend(answer)
    with pytest.raises(beads_mod.RemoteUnavailable) as err:
        asyncio.run(be.run(["bd", "show", "sz-1", *milestone.CliBoard.SHOW_FLAGS], "."))
    assert "host-m" in str(err.value)
    assert "must be upgraded to new claunch code" in str(err.value)
    assert [c["op"] for c in calls] == ["show.many"]


OLD_LIMIT_REFUSAL = "refused: ready.parent carries no key limit (it carries: parent)"


@pytest.mark.parametrize("rows, cut", [(99, False), (100, True)])
def test_an_old_host_is_asked_again_without_the_limit(rows, cut):
    """claunch-thulc: a host on older code refuses the ``limit`` key; the
    query goes again without it. Fewer than 100 rows are the whole set;
    exactly 100 may be cut and come back marked with the warning."""
    def answer(body):
        if "limit" in body["payload"]:
            raise RuntimeError(OLD_LIMIT_REFUSAL)
        return {"items": [{"id": f"sz-{i}"} for i in range(rows)]}
    be, calls = _backend(answer)
    code, out, _ = asyncio.run(be.run(["bd", *milestone.ready_args("sz-e"), "--json"], "."))
    assert code == 0
    assert [c["payload"] for c in calls] == [{"parent": "sz-e", "limit": 0}, {"parent": "sz-e"}]
    doc = json.loads(out)
    if cut:
        assert doc["truncated"] is True and len(doc["items"]) == 100
        assert doc["warning"].startswith(milestone.READY_CUT_WARNING)
        assert "host-m" in doc["warning"]
    else:
        assert isinstance(doc, list) and len(doc) == 99


def test_another_refusal_of_the_ready_query_is_not_asked_again():
    def answer(body):
        raise RuntimeError("refused: ready.parent needs an issue 'parent'")
    be, calls = _backend(answer)
    with pytest.raises(beads_mod.RemoteUnavailable):
        asyncio.run(be.run(["bd", *milestone.ready_args("sz-e"), "--json"], "."))
    assert len(calls) == 1


# --------------------------------------------------------------------------- #
# end to end: milestone over the relay, no refusal, bounded round trips
# --------------------------------------------------------------------------- #

class _FakeHost:
    """The board host: ``BoardRoute.request`` (its policy, gates, actor
    stamping and CLI argv) over a :class:`test_milestone.FakeBoard`."""

    def __init__(self, fb: FakeBoard, monkeypatch, db: str):
        self.fb = fb
        self.trips: list = []
        self.exports = 0
        self.old = False
        self.route = beads_relay.BoardRoute(board="sz", db=db)
        monkeypatch.setattr(beads_relay.BoardRoute, "_send",
                            lambda route, op, payload: self._http(op, payload))
        monkeypatch.setattr(beads_relay, "CLI_RUNNER", self._bd)

    def export_rows(self):
        """The board as ``bd export`` writes it: each issue with the edges
        it holds (``parent-child`` to its parent, ``blocks`` to each
        blocker) and its comments."""
        out = []
        for row in self.fb.rows.values():
            deps = ([(row["parent"], "parent-child")] if row.get("parent") else []) + [
                (b, "blocks") for b in row.get("blocked_by") or []]
            item = {k: v for k, v in row.items() if k not in ("parent", "blocked_by")}
            item.update({"_type": "issue",
                         "comments": [{"text": t} for t in row.get("comments") or []],
                         "dependency_count": 0, "dependent_count": 0,
                         "dependencies": [{"issue_id": row["id"], "depends_on_id": d,
                                           "type": t} for d, t in deps]})
            out.append(item)
        return out

    async def link(self, machine, path, body):
        self.trips.append(body["op"])
        return self.route.request(body["op"], body["payload"], actor="client-m")

    def _http(self, op, p):
        fb = self.fb
        if op == "list":
            return {"items": [dict(r) for r in fb.rows.values()]}
        if op == "get":
            return fb.show(p["id"])
        if op == "update":
            patch = p["patch"]
            args = []
            if "assignee" in patch:
                args += ["--assignee", patch["assignee"]]
            for label in patch.get("add_labels", []):
                args += ["--add-label", label]
            for label in patch.get("remove_labels", []):
                args += ["--remove-label", label]
            if "description" in patch:
                args += ["--description", patch["description"]]
            fb.update(p["id"], *args)
            if "status" in patch:
                fb.rows[p["id"]]["status"] = patch["status"]
            return fb.rows[p["id"]]
        if op == "close":
            fb.close(p["id"], p.get("reason", ""))
            return fb.rows[p["id"]]
        if op == "comment.add":
            fb.comment(p["id"], p["text"])
            return {"text": p["text"]}
        if op == "dep.add":
            for edge in p["edges"]:
                fb.dep_add(edge["issue_id"], edge["depends_on_id"])
            return {"ok": True}
        if op == "create":
            iid = fb.create(p["title"], parent=p.get("parent_id"),
                            labels=p.get("labels", []), description=p.get("description", ""),
                            type=p.get("issue_type", "task"))
            return fb.rows[iid]
        raise AssertionError(f"the fake host has no {op}")

    def _bd(self, argv, cwd):
        words = argv[3:-1]
        if words[:1] == ["--actor"]:
            words = words[2:]
        if words[0] == "show":
            ids = [w for w in words[1:] if not w.startswith("-")]
            return 0, json.dumps([self.fb.show(i) for i in ids]), ""
        if words[0] == "ready":
            rows = self.fb.ready(words[2])
            # A host on code from before claunch-thulc: bd's default limit.
            return 0, json.dumps(rows[:milestone.READY_DEFAULT_LIMIT] if self.old else rows), ""
        if words[:2] == ["dep", "remove"]:
            self.fb.rows[words[2]]["blocked_by"].remove(words[3])
            return 0, json.dumps({"status": "removed"}), ""
        if words[:2] == ["export", "-o"]:
            self.exports += 1
            with open(words[2], "w", encoding="utf-8", newline="") as fh:
                for row in self.export_rows():
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            return 0, "", ""
        raise AssertionError(f"the fake bd has no {words}")


class _RelayBoard(milestone.CliBoard):
    """``CliBoard`` whose every argv crosses ``RemoteBackend``."""

    def __init__(self, backend, fb):
        self.backend = backend
        self.fb = fb
        self.cwd = "."
        self.argvs: list = []

    def repo_dir(self):
        return self.fb.repo

    def run(self, args):
        self.argvs.append(list(args))
        code, out, err = asyncio.run(self.backend.run(["bd", *args, "--json"], "."))
        assert code == 0, err
        return json.loads(out) if out.strip() else None


@pytest.fixture()
def over_relay(monkeypatch, tmp_path):
    fb = milestone_board()
    fb.actor = "client-m"   # the host stamps the admitted machine as the actor
    host = _FakeHost(fb, monkeypatch, str(tmp_path / "ws" / ".beads" / "beads.db"))
    _relay(writes=["sz"])
    monkeypatch.setattr(beads_db, "configured",
                        lambda name, doc=None: host.route.db if name == "sz" else None)
    be = beads_mod.RemoteBackend("host-m", "sz", transport=host.link)
    return _RelayBoard(be, fb), host


def test_milestone_state_reads_over_the_relay_in_constant_trips(over_relay):
    board, host = over_relay
    st = milestone.state(board, NAME)
    assert st["ready"], st
    # no refusal reached the caller, and the scope reads were one show.many
    assert host.trips.count("get") == 0
    assert host.trips.count("show.many") <= 2
    assert len(host.trips) <= 8, host.trips


def test_milestone_integrate_merges_over_the_relay(over_relay, repo):
    board, host = over_relay
    host.fb.repo = str(repo["main"])
    milestone.assign(board, NAME, "s1", "w1")
    host.trips.clear()
    out = _integrate(board, repo, BOTH_PASS)
    assert out["result"] == "merged", out
    assert host.fb.rows["s1"]["status"] == "closed"
    assert host.fb.rows["s1"]["comments"][-1].startswith("MILESTONE MERGED")
    assert "get" not in host.trips
    assert len(host.trips) <= 12, host.trips


def test_defer_and_dependency_edits_land_over_the_relay(over_relay):
    board, host = over_relay
    board.defer("s3")
    board.run(["dep", "add", "s2", "s1", "-t", "blocks"])
    assert "s1" in host.fb.rows["s2"]["blocked_by"]
    board.run(["dep", "remove", "s2", "s1"])
    assert host.fb.rows["s3"]["status"] == "deferred"
    assert "s1" not in host.fb.rows["s2"]["blocked_by"]


def test_a_label_list_is_filtered_not_answered_whole():
    rows = [{"id": "a", "labels": ["spec:x"]}, {"id": "b", "labels": ["y"]}]
    be, calls = _backend(lambda body: {"items": rows})
    _, out, _ = asyncio.run(be.run(
        ["bd", "list", "--all", "--limit", "0", "--label", "spec:x", "--json"], "."))
    assert [r["id"] for r in json.loads(out)["items"]] == ["a"]
    assert calls == [{"op": "list", "payload": {"all": True, "limit": 0}}]
    be, _ = _backend(lambda body: {"items": [{"id": "a"}]})
    with pytest.raises(beads_mod.RemoteUnavailable, match="without labels"):
        asyncio.run(be.run(["bd", "list", "--label", "spec:x"], "."))


def test_a_row_without_the_labels_key_is_an_unlabelled_issue():
    """bd leaves ``labels`` out of an issue that has none (claunch-ggjkq:
    one such row on shelter-zero-2 failed every remote ``--label`` read)."""
    rows = [{"id": "a", "labels": ["spec:x"]}, {"id": "b"},
            {"id": "c", "labels": ["spec:x", "y"]}]
    be, _ = _backend(lambda body: {"items": rows})
    _, out, _ = asyncio.run(be.run(
        ["bd", "list", "--all", "--limit", "0", "--label", "spec:x", "--json"], "."))
    assert [r["id"] for r in json.loads(out)["items"]] == ["a", "c"]


def test_an_answer_where_no_row_carries_labels_is_still_refused():
    be, _ = _backend(lambda body: {"items": [{"id": "a"}, {"id": "b"}]})
    with pytest.raises(beads_mod.RemoteUnavailable, match="without labels"):
        asyncio.run(be.run(["bd", "list", "--label", "spec:x", "--json"], "."))
    be, _ = _backend(lambda body: {"items": []})
    _, out, _ = asyncio.run(be.run(["bd", "list", "--label", "spec:x", "--json"], "."))
    assert json.loads(out)["items"] == []


def test_state_and_hold_read_a_board_with_an_unlabelled_issue(over_relay):
    """``milestone state`` and ``milestone hold`` both find the epic with
    ``list --label spec:<name>``; an unrelated unlabelled issue on the same
    board (its row has no ``labels`` key, as bd answers it) does not fail
    them (claunch-ggjkq)."""
    board, host = over_relay
    host.fb.add("loose", parent=None)
    del host.fb.rows["loose"]["labels"]
    st = milestone.state(board, NAME)
    assert st["ready"], st
    out = milestone.hold(board, NAME, "s1", "asked the user")
    assert out == {"scope": "s1", "held": True, "changed": True}
    assert milestone.LABEL_HOLD in host.fb.rows["s1"]["labels"]


def _many_scopes(monkeypatch, tmp_path, *, old):
    """105 scopes over the relay: s103 waits on open s0, s104 is in progress
    with no assignee (bd's ready leaves both out). ``old``: the host runs code
    from before claunch-thulc -- it refuses the ``limit`` key and its bd cuts
    the ready answer at 100."""
    fb = milestone_board(scopes=tuple(f"s{i}" for i in range(105)))
    fb.actor = "client-m"
    fb.rows["s103"]["blocked_by"] = ["s0"]
    fb.rows["s104"]["status"] = "in_progress"
    host = _FakeHost(fb, monkeypatch, str(tmp_path / "ws" / ".beads" / "beads.db"))
    host.old = old
    if old:
        monkeypatch.setitem(beads_relay.CLI_KEYS, "ready.parent", ("parent",))
    _relay(writes=["sz"])
    monkeypatch.setattr(beads_db, "configured",
                        lambda name, doc=None: host.route.db if name == "sz" else None)
    be = beads_mod.RemoteBackend("host-m", "sz", transport=host.link)
    return _RelayBoard(be, fb), host


def test_a_new_host_answers_every_ready_scope(monkeypatch, tmp_path):
    """claunch-thulc: past the hundredth, a ready scope is ready."""
    board, _ = _many_scopes(monkeypatch, tmp_path, old=False)
    st = milestone.state(board, NAME)
    assert len(st["ready"]) == 103 and st["ready"][-1] == "s102"
    assert "s103" in st["blocked"] and "s104" in st["blocked"]
    assert st["unknown"] == [] and st["warnings"] == []


def test_an_old_hosts_cut_answer_is_judged_from_the_rows(monkeypatch, tmp_path):
    """The scopes a cut answer left out are not read as blocked: each is
    judged by bd's ready rule from its own row; one that cannot be judged is
    unknown, and assign does not refuse it. The warning rides in the state."""
    board, host = _many_scopes(monkeypatch, tmp_path, old=True)
    st = milestone.state(board, NAME)
    assert st["ready"][-3:] == ["s100", "s101", "s102"] and len(st["ready"]) == 103
    assert st["blocked"] == ["s103"]
    assert st["unknown"] == ["s104"]
    assert len(st["warnings"]) == 1
    assert st["warnings"][0].startswith(milestone.READY_CUT_WARNING) and "host-m" in st["warnings"][0]
    got = milestone.assign(board, NAME, "s104", "w1", concurrency=2)
    assert got["ready_unknown"] is True and got["warnings"] == st["warnings"]
    assert host.fb.rows["s104"]["assignee"] == "w1"
    assert "ready 여부 미확인으로 배정" in host.fb.rows["s104"]["comments"][-1]
    with pytest.raises(milestone.MilestoneError, match="not ready"):
        milestone.assign(board, NAME, "s103", "w2", concurrency=5)

