"""Reference graph (claunch-5cijd.15): store, ids, existence, extractors,
model candidates, read API."""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
import time
from datetime import datetime, timezone

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import ctxsum, refgraph as rg, refgraph_api, refgraph_extract as rx
from claude_launcher.daemon import refgraph_store as rs

NOW = 1_794_000_000.0


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def graph(tmp_path):
    g = rs.Graph(tmp_path / "rg" / "refgraph.sqlite")
    yield g
    g.close()


def _resolver(**sets):
    """A resolver over fixed id sets; ``boards`` maps a prefix to its ids."""
    boards = sets.pop("boards", {})
    lookups = {k: (lambda ids: lambda raw: raw if raw in ids else None)(set(v))
               for k, v in sets.items()}
    return rg.Resolver(lookups, boards={p: (lambda ids: lambda raw: raw if raw in ids else None)(set(v))
                                        for p, v in boards.items()})


# --------------------------------------------------------------------------- #
# store
# --------------------------------------------------------------------------- #
def test_store_is_append_only_and_dedupes_same_evidence(graph):
    e = rg.edge("session:a", "spawned", "session:b", at=NOW, evidence="session:b")
    assert graph.add([e], now=NOW) == 1
    assert graph.add([e], now=NOW + 1) == 0
    assert graph.add([{**e, "evidence": "other"}], now=NOW) == 1
    assert len(graph.neighbors("session:a")) == 2


def test_retraction_hides_the_edge_and_keeps_rows(graph):
    e = rg.edge("issue:x-1a2", "blocks", "issue:x-3b4", at=NOW, evidence="e")
    graph.add([e], now=NOW)
    graph.retract(e, evidence="user", now=NOW + 5)
    assert graph.neighbors("issue:x-1a2") == []
    # a later re-record (new evidence) is live again
    graph.add([{**e, "evidence": "e2"}], now=NOW + 10)
    assert [r["evidence"] for r in graph.neighbors("issue:x-1a2")] == ["e2"]


def test_conf_and_quote_only_on_model_edges(graph):
    graph.add([rg.edge("a:1", "mentions", "b:2", at=NOW, conf=0.9, quote="q"),
               rg.edge("a:1", "fixes", "b:2", at=NOW, src="model", conf=0.7, quote="q")],
              now=NOW)
    rows = {r["src"]: r for r in graph.neighbors("a:1")}
    assert rows["code"]["conf"] is None and rows["code"]["quote"] == ""
    assert rows["model"]["conf"] == 0.7 and rows["model"]["quote"] == "q"


def test_between_and_stats_count_by_src_and_rel(graph):
    graph.add([rg.edge("a:1", "mentions", "b:2", at=NOW),
               rg.edge("a:1", "mentions", "b:3", at=NOW + 10),
               rg.edge("a:1", "fixes", "b:2", at=NOW + 20, src="model", conf=0.5, quote="q"),
               rg.edge("a:1", "mentions", "b:4", at=NOW + 99999)], now=NOW)
    assert len(graph.between(NOW, NOW + 100)) == 3
    graph.count_unresolved({"issue": ["x-zzz", "x-yyy"], "commit": ["abc1234"]}, src="code",
                           now=NOW, samples={"issue": "x-zzz"})
    graph.count_unresolved({"issue": ["x-www"]}, src="code", now=NOW)
    st = graph.stats(NOW, NOW + 100)
    assert st["edges"] == {"code": {"mentions": 2}, "model": {"fixes": 1}}
    tally = {(u["src"], u["kind"]): u["count"] for u in st["unresolved"]}
    assert tally == {("code", "issue"): 3, ("code", "commit"): 1}


def test_add_refuses_a_row_without_src(graph):
    with pytest.raises(ValueError):
        graph.add([{"from": "a:1", "rel": "x", "to": "b:2", "src": "user"}])


# --------------------------------------------------------------------------- #
# ids in text, existence
# --------------------------------------------------------------------------- #
def test_ids_in_text_finds_each_kind_once():
    text = ("claunch-5cijd.15 와 gds6-szil.24, qa-1a2b3c4d, th-6b1831, m-61fe899b, "
            "msg-392af4ef7845, ask2-0a1b2c3d, 212c1964e 다시 claunch-5cijd.15")
    got = rg.ids_in(text, board_prefixes=["claunch", "gds6"])
    assert got == [("issue", "claunch-5cijd.15"), ("issue", "gds6-szil.24"),
                   ("qa", "qa-1a2b3c4d"), ("thread", "th-6b1831"), ("tmsg", "m-61fe899b"),
                   ("mesh", "msg-392af4ef7845"), ("gate", "ask2-0a1b2c3d"),
                   ("commit", "212c1964e")]


def test_short_hash_and_hex_words_are_not_commits():
    assert rg.ids_in("abc1234 abc123 defaced 1234567 cafe12") == [("commit", "abc1234")]
    r = _resolver(commit=["abc123"])
    assert r.resolve("commit", "abc123") is None          # 6 chars: refused before lookup


def test_board_prefix_picks_the_board():
    r = _resolver(boards={"claunch": ["claunch-5cijd"], "gds6": ["gds6-szil"]})
    assert r.resolve("issue", "claunch-5cijd") == "issue:claunch-5cijd"
    assert r.resolve("issue", "gds6-szil") == "issue:gds6-szil"
    # an id on the wrong board, and a prefix no board has
    assert r.resolve("issue", "gds6-5cijd") is None
    assert r.resolve("issue", "other-5cijd") is None
    # only known prefixes are read out of text
    assert rg.ids_in("other-5cijd claunch-5cijd", board_prefixes=r.board_prefixes) == [
        ("issue", "claunch-5cijd")]


def test_longest_prefix_wins():
    r = _resolver(boards={"gds": ["gds-a1b"], "gds6": ["gds6-a1b"]})
    assert r.board_of("gds6-a1b") == "gds6"
    assert r.resolve("issue", "gds6-a1b") == "issue:gds6-a1b"


def test_nonexistent_ids_are_counted_not_recorded():
    r = _resolver(qa=["qa-1a2b3c4d"])
    tally = rg.Tally()
    edges = rg.mention_edges(r, tally, "tmsg:m-00000001",
                             "qa-1a2b3c4d and qa-ffffffff", at=NOW)
    assert [e["to"] for e in edges] == ["qa:qa-1a2b3c4d"]
    assert tally.counts == {"qa": 1} and tally.samples == {"qa": "qa-ffffffff"}


def test_a_failing_lookup_resolves_nothing():
    def boom(raw):
        raise RuntimeError("store gone")
    r = rg.Resolver({"qa": boom})
    assert r.resolve("qa", "qa-1a2b3c4d") is None


# --------------------------------------------------------------------------- #
# extractors
# --------------------------------------------------------------------------- #
def test_spawn_edges():
    r = _resolver(session=["s1", "s2", "s3"])
    t = rg.Tally()
    edges = rx.spawn_edges([{"name": "s2", "parent": "s1"}, {"name": "s3", "parent": "gone"},
                            {"name": "s1", "parent": None}], r, t, now=NOW)
    assert [(e["from"], e["rel"], e["to"]) for e in edges] == [
        ("session:s1", "spawned", "session:s2")]
    assert t.counts == {"session": 1}


def test_board_edges_assignee_deps_and_mentions():
    r = _resolver(session=["s7341-h"], qa=["qa-1a2b3c4d"],
                  boards={"claunch": ["claunch-p1d", "claunch-c1d", "claunch-b1d"]})
    t = rg.Tally()
    issues = [{"id": "claunch-p1d", "created_at": "2026-11-17T05:00:00Z"},
              {"id": "claunch-c1d", "assignee": "s7341-h",
               "description": "see qa-1a2b3c4d and claunch-zz9"},
              {"id": "claunch-b1d"}]
    deps = [{"from": "claunch-c1d", "to": "claunch-p1d", "type": "parent-child"},
            {"from": "claunch-c1d", "to": "claunch-b1d", "type": "blocks"},
            {"from": "claunch-b1d", "to": "claunch-p1d", "type": "related"}]
    got = {(e["from"], e["rel"], e["to"]) for e in rx.board_edges(issues, deps, r, t, now=NOW)}
    assert got == {("issue:claunch-c1d", "assigned", "session:s7341-h"),
                   ("issue:claunch-c1d", "mentions", "qa:qa-1a2b3c4d"),
                   ("issue:claunch-p1d", "parent_of", "issue:claunch-c1d"),
                   ("issue:claunch-b1d", "blocks", "issue:claunch-c1d"),
                   ("issue:claunch-b1d", "related", "issue:claunch-p1d")}
    assert t.counts == {"issue": 1}          # claunch-zz9


def test_commit_edges_from_trailer(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(git[:3] + ["init", "-q"], check=True)
    (repo / "f").write_text("1")
    subprocess.run(git + ["add", "f"], check=True)
    subprocess.run(git + ["commit", "-q", "-m",
                          "first\n\nfixes claunch-c1d\n\nClaunch-Session: s7341-h"], check=True)
    commits = rx.git_commits(str(repo))
    assert len(commits) == 1 and commits[0]["session"] == "s7341-h"
    sha = commits[0]["sha"]
    lookup = rx.git_lookup([str(repo)])
    assert lookup(sha[:7]) == sha
    assert lookup("0000000") is None
    r = rg.Resolver({"session": lambda x: x if x == "s7341-h" else None, "commit": lookup},
                    boards={"claunch": lambda x: x if x == "claunch-c1d" else None})
    t = rg.Tally()
    got = {(e["from"], e["rel"], e["to"]) for e in rx.commit_edges(commits, r, t, now=NOW)}
    assert got == {("session:s7341-h", "committed", f"commit:{sha}"),
                   (f"commit:{sha}", "mentions", "issue:claunch-c1d")}
    # a short hash in text resolves to the full sha
    assert r.resolve_any(sha[:9]) == f"commit:{sha}"


def test_mesh_edges_reply_and_author():
    r = _resolver(session=["s7341"], mesh=["msg-aaaaaaaaaaaa", "msg-bbbbbbbbbbbb"])
    t = rg.Tally()
    msgs = [{"id": "msg-bbbbbbbbbbbb", "from": "s7341", "reply_to": "msg-aaaaaaaaaaaa",
             "ts": NOW, "body": "ack msg-cccccccccccc"}]
    got = {(e["from"], e["rel"], e["to"]) for e in rx.mesh_edges(
        msgs, lambda h: {"s7341": "s7341"}.get(h), r, t, now=NOW)}
    assert got == {("session:s7341", "authored", "mesh:msg-bbbbbbbbbbbb"),
                   ("mesh:msg-bbbbbbbbbbbb", "reply_to", "mesh:msg-aaaaaaaaaaaa")}
    assert t.counts == {"mesh": 1}


def test_thread_and_qa_edges():
    r = _resolver(thread=["th-aaaaaa"], tmsg=["m-00000001", "m-00000002"], qa=["qa-11111111"])
    t = rg.Tally()
    got = {(e["from"], e["rel"], e["to"]) for e in rx.thread_edges(
        [{"id": "th-aaaaaa", "qa": "qa-11111111"}],
        [{"mid": "m-00000002", "thread": "th-aaaaaa", "reply_to": "m-00000001",
          "body": "re qa-11111111", "at": "2026-11-17T05:00:00Z"}], r, t, now=NOW)}
    assert got == {("thread:th-aaaaaa", "subject", "qa:qa-11111111"),
                   ("tmsg:m-00000002", "in", "thread:th-aaaaaa"),
                   ("tmsg:m-00000002", "reply_to", "tmsg:m-00000001"),
                   ("tmsg:m-00000002", "mentions", "qa:qa-11111111")}
    got = {(e["from"], e["rel"], e["to"]) for e in rx.qa_edges(
        [{"id": "qa-11111111", "thread": "th-aaaaaa", "title": "x", "body": ""}], r, t, now=NOW)}
    assert got == {("qa:qa-11111111", "filed_from", "thread:th-aaaaaa")}


def test_knowledge_refs():
    r = _resolver(knowledge=["k1"], session=["s29"], file=["docs/knowledge.md"],
                  boards={"claunch": ["claunch-c1d"]})
    t = rg.Tally()
    got = {(e["from"], e["rel"], e["to"]) for e in rx.knowledge_edges(
        [{"id": "k1", "refs": ["claunch-c1d", "s29", "docs/knowledge.md", "nowhere/x"]}],
        r, t, now=NOW)}
    assert got == {("knowledge:k1", "refs", "issue:claunch-c1d"),
                   ("knowledge:k1", "refs", "session:s29"),
                   ("knowledge:k1", "refs", "file:docs/knowledge.md")}
    assert t.counts == {"ref": 1}


# --------------------------------------------------------------------------- #
# model candidates
# --------------------------------------------------------------------------- #
FAKE_ANSWER = json.dumps({
    "title": "t", "summary": "s", "decisions": [], "open": [],
    "relations": [
        {"from": "m-00000002", "rel": "decides", "to": "qa-11111111",
         "quote": "qa-11111111 은 A로 정한다", "conf": 0.8},
        {"from": "self", "rel": "fixes", "to": "claunch-c1d", "quote": "고쳤다", "conf": 1.4},
        {"from": "self", "rel": "fixes", "to": "claunch-zz9", "quote": "없는 이슈", "conf": 0.6},
        {"from": "self", "rel": "Mentions", "to": "claunch-c1d", "quote": "q", "conf": 0.9},
        {"from": "self", "rel": "blocks", "to": "claunch-c1d", "quote": "q", "conf": 0.5},
        {"from": "self", "rel": "fixes", "to": "claunch-c1d", "quote": "", "conf": 0.9},
        "garbage",
    ]}, ensure_ascii=False)


def test_model_candidates_parse_and_filter():
    cands = rg.model_candidates(ctxsum.parse_json(FAKE_ANSWER))
    assert [(c["from"], c["rel"], c["to"], c["conf"]) for c in cands] == [
        ("m-00000002", "decides", "qa-11111111", 0.8),
        ("self", "fixes", "claunch-c1d", 1.0),
        ("self", "fixes", "claunch-zz9", 0.6),
        ("self", "mentions", "claunch-c1d", 0.9),
        ("self", "blocks", "claunch-c1d", 0.5)]
    assert rg.model_candidates({"relations": "x"}) == []
    assert rg.model_candidates(None) == []


def test_segment_fields_carry_relations_and_prompt_asks_for_them():
    fields = ctxsum.segment_fields(ctxsum.parse_json(FAKE_ANSWER))
    assert len(fields["relations"]) == 5
    instructions, _ = ctxsum.segment_parts(["d"], "", "default")
    assert '"relations"' in instructions and "self" in instructions
    # the prompt offers exactly the rels the rules keep
    assert "|".join(rg.MODEL_RELS) in instructions and "mentions" not in rg.MODEL_RELS


def test_model_edges_need_both_ends():
    r = _resolver(session=["s7341-h"], tmsg=["m-00000002"], qa=["qa-11111111"],
                  boards={"claunch": ["claunch-c1d"]})
    t = rg.Tally()
    cands = rg.model_candidates(ctxsum.parse_json(FAKE_ANSWER))
    edges = rg.model_edges(cands, r, t, session="s7341-h", segment_id=42, at=NOW)
    assert [(e["from"], e["rel"], e["to"], e["src"], e["evidence"]) for e in edges] == [
        ("tmsg:m-00000002", "decides", "qa:qa-11111111", "model", "segment:42"),
        ("session:s7341-h", "fixes", "issue:claunch-c1d", "model", "segment:42")]
    assert edges[0]["quote"] == "qa-11111111 은 A로 정한다" and edges[0]["conf"] == 0.8
    # rule 1 (rel allowlist) and rule 3 (conf floor) are counted, not recorded
    assert t.counts == {"issue": 1, rg.DROP_REL: 1, rg.DROP_CONF: 1}


def test_model_edges_floor_is_inclusive():
    r = _resolver(session=["s7341-h"], boards={"claunch": ["claunch-c1d"]})
    t = rg.Tally()
    at_floor = [{"from": "self", "rel": "follows", "to": "claunch-c1d", "quote": "q",
                 "conf": rg.MODEL_MIN_CONF}]
    assert len(rg.model_edges(at_floor, r, t, session="s7341-h", segment_id=1, at=NOW)) == 1
    below = [{**at_floor[0], "conf": rg.MODEL_MIN_CONF - 0.01}]
    assert rg.model_edges(below, r, t, session="s7341-h", segment_id=1, at=NOW) == []
    assert t.counts == {rg.DROP_CONF: 1}


def test_model_edges_skip_pairs_a_code_edge_joins():
    """Rule 2: a code edge between the same two nodes, either direction."""
    r = _resolver(session=["s7341-h"], boards={"claunch": ["claunch-c1d", "claunch-p1d"]})
    t = rg.Tally()
    seen = []

    def has_code(a, b):
        seen.append((a, b))
        return {a, b} == {"issue:claunch-p1d", "issue:claunch-c1d"}
    cands = [{"from": "claunch-c1d", "rel": "follows", "to": "claunch-p1d", "quote": "q", "conf": 0.8},
             {"from": "self", "rel": "fixes", "to": "claunch-c1d", "quote": "q", "conf": 0.8}]
    edges = rg.model_edges(cands, r, t, session="s7341-h", segment_id=3, at=NOW,
                           has_code=has_code)
    assert [(e["from"], e["to"]) for e in edges] == [("session:s7341-h", "issue:claunch-c1d")]
    assert t.counts == {rg.DROP_CODE: 1}
    assert seen[0] == ("issue:claunch-c1d", "issue:claunch-p1d")


def test_graph_joined_either_way_and_respects_retraction(graph):
    e = {"from": "issue:claunch-p1d", "rel": "parent_of", "to": "issue:claunch-c1d",
         "src": "code", "evidence": "issue:claunch-c1d"}
    graph.add([e], now=NOW)
    graph.add([{**e, "from": "session:s1", "to": "issue:claunch-x1y", "src": "model",
                "conf": 0.9}], now=NOW)
    assert graph.joined("issue:claunch-c1d", "issue:claunch-p1d")
    assert graph.joined("issue:claunch-p1d", "issue:claunch-c1d")
    assert not graph.joined("session:s1", "issue:claunch-x1y")      # model only
    graph.retract(e, evidence="test", now=NOW + 1)
    assert not graph.joined("issue:claunch-c1d", "issue:claunch-p1d")


def test_joined_does_not_wait_for_a_writers_transaction(graph):
    """claunch-0ephi.19: the model pass calls ``joined`` on the event loop,
    once per candidate. A scan's write transaction on the shared connection
    held those calls for up to 0.9 s in the boot window; reads run on their
    own connection, so a writer must not block them."""
    e = {"from": "issue:claunch-a1b", "rel": "blocks", "to": "issue:claunch-c1d",
         "src": "code", "evidence": "e"}
    graph.add([e], now=NOW)
    holding, release = threading.Event(), threading.Event()

    def writer():
        with graph._db.write() as db:
            db.execute("INSERT INTO edges (at, src_node, rel, dst_node, src, evidence, "
                       "recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (NOW, "session:busy", "mentions", "issue:claunch-z9z", "code", "busy", NOW))
            holding.set()
            release.wait(5)

    t = threading.Thread(target=writer, daemon=True)
    t.start()
    assert holding.wait(5)
    try:
        started = time.monotonic()
        assert graph.joined("issue:claunch-a1b", "issue:claunch-c1d")
        assert time.monotonic() - started < 1.0
    finally:
        release.set()
        t.join(5)


# --------------------------------------------------------------------------- #
# scanner + API over fake stores
# --------------------------------------------------------------------------- #
class _Def:
    def __init__(self, name, parent=None, cwd=None):
        self.name, self.parent, self.cwd = name, parent, cwd


class _Sess:
    def __init__(self, name, parent=None):
        self.sdef = _Def(name, parent)

    def status(self):
        return "idle"


class _Mgr:
    def __init__(self, sessions):
        self._s = sessions

    def list(self):
        return self._s


class _Board:
    def __init__(self, rows, deps):
        self.rows, self.deps = rows, deps

    async def boards_view(self, sessions):
        return {"boards": [{"issue_prefix": "claunch", "root": "/nonexistent-board"}]}

    async def issues(self, root):
        return self.rows

    async def edges(self, root, rows):
        return self.deps


def _app(graph):
    app = web.Application()
    app["manager"] = _Mgr([_Sess("s7341"), _Sess("s7341-h", parent="s7341")])
    app["beads"] = _Board(
        [{"id": "claunch-p1d", "title": "부모", "status": "open"},
         {"id": "claunch-c1d", "title": "자식", "status": "in_progress", "assignee": "s7341-h",
          "description": "claunch-nope 참조"}],
        [{"from": "claunch-c1d", "to": "claunch-p1d", "type": "parent-child"}])
    scanner = refgraph_api.install(app)
    scanner._graph = graph
    return app, scanner


def test_scan_records_and_counts(graph):
    app, scanner = _app(graph)
    out = run(scanner.scan(now=NOW))
    assert out["added"]["spawn"] == 1 and out["added"]["board"] == 2
    assert out["unresolved"] == {"issue": 1}
    # a second pass records nothing new
    assert sum(run(scanner.scan(now=NOW + 1))["added"].values()) == 0
    # ... and the same unresolved string is not counted again that day
    for i in range(4):
        run(scanner.scan(now=NOW + 2 + i))
    st = graph.stats(NOW - 10, NOW + 10)
    assert st["unresolved"][0]["count"] == 1 and st["unresolved"][0]["sample"] == "claunch-nope"
    # a new day counts it again
    run(scanner.scan(now=NOW + 86400))
    st = graph.stats(NOW + 86400 - 10, NOW + 86400 + 10)
    assert st["unresolved"][0]["count"] == 1


# --------------------------------------------------------------------------- #
# the mesh step reads each log from where the last pass stopped (claunch-hh38g)
# --------------------------------------------------------------------------- #
class _Member:
    def __init__(self, session):
        self.session = session


class _Mesh:
    def __init__(self, name, messages):
        self.name, self.messages = name, messages
        self.members = {"a": _Member("s7341"), "b": _Member("s7341-h")}


class _MeshMgr:
    def __init__(self, meshes):
        self.meshes = meshes

    def list(self):
        return list(self.meshes)

    def history(self, name, limit=50):
        m = next(x for x in self.meshes if x.name == name)
        return m.messages[-limit:] if limit > 0 else list(m.messages)


#: Message stamps older than the retry window, so a pass reads each message
#: once unless a test puts it inside the window on purpose.
OLD = NOW - 2 * rx.MESH_RETRY_SECONDS


def _msgs(tag, n, start=0, ts0=OLD):
    return [{"id": f"msg-{tag}{j:08d}", "from": "a" if j % 2 else "b", "ts": ts0 + j,
             "body": f"see msg-{tag}{max(j - 1, 0):08d} claunch-c1d claunch-zz{j}",
             **({"reply_to": f"msg-{tag}{j - 1:08d}"} if j else {})}
            for j in range(start, start + n)]


def _mesh_app(graph, meshes):
    app, scanner = _app(graph)
    app["mesh"] = _MeshMgr(meshes)
    return app, scanner


def _mesh_rows(graph):
    with graph._db.use() as db:
        return sorted(tuple(r) for r in db.execute(
            "SELECT src_node, rel, dst_node, evidence FROM edges "
            "WHERE src = 'code' AND evidence LIKE 'mesh:%'"))


def _spy_mesh_edges(monkeypatch):
    handed = []
    real = rx.mesh_edges

    def spy(messages, *a, **k):
        messages = list(messages)
        handed.append([m["id"] for m in messages])
        return real(messages, *a, **k)

    monkeypatch.setattr(rx, "mesh_edges", spy)
    return handed


def test_mesh_step_records_the_same_edges_as_reading_every_log(graph, tmp_path):
    """Edges equal those of handing each whole log to mesh_edges, the pass
    before the cursor."""
    meshes = [_Mesh("m1", _msgs("aa", 5)), _Mesh("m2", _msgs("bb", 3)), _Mesh("m3", [])]
    app, scanner = _mesh_app(graph, meshes)
    run(scanner.scan(now=NOW))

    ref = rs.Graph(tmp_path / "ref" / "refgraph.sqlite")
    try:
        resolver, _ = run(scanner.resolver())
        for m in meshes:
            ref.add(rx.mesh_edges(m.messages, lambda h, m=m: m.members[h].session, resolver,
                                  rg.Tally(), now=NOW), now=NOW)
        assert _mesh_rows(graph) == _mesh_rows(ref)
        assert len(_mesh_rows(graph)) > 8
    finally:
        ref.close()


def test_mesh_step_reads_only_messages_past_the_cursor(graph, monkeypatch):
    meshes = [_Mesh("m1", _msgs("aa", 4)), _Mesh("m2", _msgs("bb", 2))]
    app, scanner = _mesh_app(graph, meshes)
    handed = _spy_mesh_edges(monkeypatch)
    run(scanner.scan(now=NOW))
    assert sorted(len(h) for h in handed) == [2, 4]

    handed.clear()
    out = run(scanner.scan(now=NOW + 1))
    assert handed == [] and out["added"]["mesh"] == 0

    meshes[1].messages += _msgs("bb", 1, start=2)
    out = run(scanner.scan(now=NOW + 2))
    assert handed == [["msg-bb00000002"]]
    assert out["added"]["mesh"] > 0
    assert graph.cursor(rx.MESH_CURSOR) == {"m1": [4, "msg-aa00000003"],
                                            "m2": [3, "msg-bb00000002"]}


def test_mesh_step_rereads_a_log_that_was_cut_or_rewritten(graph, monkeypatch):
    meshes = [_Mesh("m1", _msgs("aa", 4))]
    app, scanner = _mesh_app(graph, meshes)
    run(scanner.scan(now=NOW))
    handed = _spy_mesh_edges(monkeypatch)

    # the front was cut: position 4 no longer holds the id the mark names
    meshes[0].messages = meshes[0].messages[2:] + _msgs("aa", 2, start=4)
    out = run(scanner.scan(now=NOW + 1))
    assert handed == [[f"msg-aa{j:08d}" for j in range(2, 6)]]
    assert out["added"]["mesh"] > 0
    assert graph.cursor(rx.MESH_CURSOR) == {"m1": [4, "msg-aa00000005"]}

    # a mark of another shape reads the mesh again from the start too
    graph.set_cursor(rx.MESH_CURSOR, {"m1": 4})
    handed.clear()
    assert run(scanner.scan(now=NOW + 2))["added"]["mesh"] == 0
    assert len(handed) == 1 and len(handed[0]) == 4


def test_mesh_step_thread_hops_do_not_grow_with_the_mesh_count(graph, monkeypatch):
    """Two thread hops per mesh made 5,730 a pass at 2,865 meshes."""
    hops = []
    real = asyncio.to_thread

    async def counting(fn, *a, **k):
        hops.append(getattr(fn, "__name__", repr(fn)))
        return await real(fn, *a, **k)

    monkeypatch.setattr(rx.asyncio, "to_thread", counting)

    def hops_for(count):
        g = rs.Graph(graph.path.parent / f"g{count}" / "refgraph.sqlite")
        try:
            _, scanner = _mesh_app(g, [_Mesh(f"m{i}", _msgs(f"{i:02d}", 2)) for i in range(count)])
            hops.clear()
            run(scanner.scan(now=NOW))
            return len(hops)
        finally:
            g.close()

    assert hops_for(3) == hops_for(30)


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _issue_targets(graph):
    return {dst for _, rel, dst, _ in _mesh_rows(graph) if dst.startswith("issue:")}


@pytest.mark.parametrize("stamp", [float, _iso], ids=["epoch", "iso"])
def test_mesh_step_retries_a_reference_that_resolves_on_a_later_pass(graph, stamp):
    """A message of the last hour is read again, so an issue the board did
    not know on the first pass becomes an edge once it does."""
    msgs = _msgs("aa", 3, ts0=NOW - 600)
    for m in msgs:
        m["ts"] = stamp(m["ts"])
    app, scanner = _mesh_app(graph, [_Mesh("m1", msgs)])
    run(scanner.scan(now=NOW))
    assert "issue:claunch-zz1" not in _issue_targets(graph)

    app["beads"].rows.append({"id": "claunch-zz1", "title": "늦게 생긴 이슈", "status": "open"})
    out = run(scanner.scan(now=NOW + 60))
    assert "issue:claunch-zz1" in _issue_targets(graph)
    assert out["added"]["mesh"] > 0


@pytest.mark.parametrize("stamp", [float, _iso], ids=["epoch", "iso"])
def test_mesh_step_retry_window_ends_after_an_hour(graph, monkeypatch, stamp):
    msgs = _msgs("aa", 2, ts0=NOW)
    for m in msgs:
        m["ts"] = stamp(m["ts"])
    app, scanner = _mesh_app(graph, [_Mesh("m1", msgs)])
    run(scanner.scan(now=NOW + 1))
    handed = _spy_mesh_edges(monkeypatch)

    # msg 0 is exactly an hour old, msg 1 one second younger: both inside
    run(scanner.scan(now=NOW + rx.MESH_RETRY_SECONDS))
    assert handed == [["msg-aa00000000", "msg-aa00000001"]]
    # a second later msg 0 has left the window
    handed.clear()
    run(scanner.scan(now=NOW + rx.MESH_RETRY_SECONDS + 1))
    assert handed == [["msg-aa00000001"]]
    handed.clear()
    run(scanner.scan(now=NOW + rx.MESH_RETRY_SECONDS + 2))
    assert handed == []


def test_mesh_step_does_not_keep_a_message_with_an_unreadable_stamp(graph, monkeypatch):
    """A broken or missing ts counts as old: the message is read once, not
    on every pass."""
    msgs = _msgs("aa", 3, ts0=NOW - 60)
    msgs[1]["ts"] = "not a time"
    del msgs[2]["ts"]
    app, scanner = _mesh_app(graph, [_Mesh("m1", msgs)])
    run(scanner.scan(now=NOW))
    handed = _spy_mesh_edges(monkeypatch)
    run(scanner.scan(now=NOW + 1))
    assert handed == []


def test_record_model_through_scanner(graph):
    app, scanner = _app(graph)
    cands = [{"from": "self", "rel": "fixes", "to": "claunch-c1d", "quote": "q", "conf": 0.9},
             {"from": "self", "rel": "fixes", "to": "claunch-zz9", "quote": "q", "conf": 0.9}]
    out = run(scanner.record_model("s7341-h", 7, cands, now=NOW))
    assert out == {"added": 1, "unresolved": {"issue": 1}}
    [e] = graph.neighbors("session:s7341-h", src="model")
    assert e["evidence"] == "segment:7"
    # after the scan the board's assignee edge joins the same two nodes
    run(scanner.scan(now=NOW))
    out = run(scanner.record_model("s7341-h", 8, cands[:1], now=NOW))
    assert out == {"added": 0, "unresolved": {rg.DROP_CODE: 1}}


def test_record_model_resolves_off_the_loop_thread(graph, monkeypatch):
    """Resolving the candidates reads SQLite; on the loop thread that held
    the daemon for 68 s and 102 s (claunch-8o41a)."""
    app, scanner = _app(graph)
    seen = []
    real = rg.model_edges

    def spy(*args, **kwargs):
        seen.append(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(rg, "model_edges", spy)
    cands = [{"from": "self", "rel": "fixes", "to": "claunch-c1d", "quote": "q", "conf": 0.9}]

    async def go():
        loop_thread = threading.get_ident()
        out = await scanner.record_model("s7341-h", 7, cands, now=NOW)
        return loop_thread, out

    loop_thread, out = run(go())
    assert out == {"added": 1, "unresolved": {}}
    assert seen and loop_thread not in seen


def test_api_node_edges_stats(graph):
    app, scanner = _app(graph)

    async def go():
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await scanner.scan(now=NOW)
            r = await client.get("/api/refgraph/node", params={"id": "issue:claunch-c1d"})
            body = await r.json()
            assert r.status == 200
            rels = {(e["from"], e["rel"], e["to"]) for e in body["edges"]}
            assert ("issue:claunch-p1d", "parent_of", "issue:claunch-c1d") in rels
            assert ("issue:claunch-c1d", "assigned", "session:s7341-h") in rels
            # title/status read from the board at answer time
            assert body["nodes"]["issue:claunch-p1d"] == {"title": "부모", "status": "open"}
            r = await client.get("/api/refgraph/node",
                                 params={"id": "issue:claunch-c1d", "direction": "in"})
            assert {e["rel"] for e in (await r.json())["edges"]} == {"parent_of"}
            r = await client.get("/api/refgraph/node", params={"id": "nokind"})
            assert r.status == 400
            r = await client.get("/api/refgraph/edges", params={
                "since": str(NOW - 1), "until": str(NOW + 1), "src": "code"})
            assert len((await r.json())["edges"]) == 3
            r = await client.get("/api/refgraph/edges", params={"src": "user"})
            assert r.status == 400
            r = await client.get("/api/refgraph/stats", params={
                "since": str(NOW - 1), "until": str(NOW + 1)})
            st = await r.json()
            assert st["edges"]["code"] == {"spawned": 1, "parent_of": 1, "assigned": 1}
            r = await client.post("/api/refgraph/scan")
            assert r.status == 200
        finally:
            await client.close()

    run(go())


def test_thread_owners_names_the_thread_session(tmp_path):
    """claunch-5cijd.12: ``owners`` maps a thread and a message of it to the
    session that owns the thread; an id the store does not hold is left out."""
    from claude_launcher.threads.store import ThreadStore
    store = ThreadStore(tmp_path / "threads.sqlite3")
    t = store.open("user", "s-own", "주제", "첫 메시지")["thread"]
    msg = store.post("user", t["id"], "둘째")
    mid = msg["message"]["id"]
    got = refgraph_api.thread_owners(store, [f"thread:{t['id']}", f"tmsg:{mid}",
                                             "tmsg:m-00000000", "session:s-own"])
    assert got == {f"thread:{t['id']}": "s-own", f"tmsg:{mid}": "s-own"}
    assert refgraph_api.thread_owners(None, [f"thread:{t['id']}"]) == {}


def test_api_edges_owners(graph, tmp_path):
    """``owners=1`` answers the owner of each thread/tmsg end; without it the
    key is absent."""
    from claude_launcher.threads.store import ThreadStore
    app, scanner = _app(graph)
    store = ThreadStore(tmp_path / "threads.sqlite3")
    app["threads"] = store
    t = store.open("user", "s-own", "주제", "첫 메시지")["thread"]
    graph.add([{"at": NOW, "from": f"thread:{t['id']}", "rel": "mentions",
                "to": "session:s7341-h", "src": "code", "evidence": "x"}])

    async def go():
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            window = {"since": str(NOW - 1), "until": str(NOW + 1)}
            body = await (await client.get("/api/refgraph/edges", params=window)).json()
            assert "owners" not in body
            body = await (await client.get("/api/refgraph/edges",
                                           params={**window, "owners": "1"})).json()
            assert body["owners"] == {f"thread:{t['id']}": "s-own"}
        finally:
            await client.close()

    run(go())


def test_summarizer_hands_relations_to_the_graph(tmp_path, monkeypatch):
    """The segment pass records candidates once, from the same call."""
    from claude_launcher.daemon import briefing, ctxsum_store
    calls = []

    async def fake_llm(llm, content, **kw):
        calls.append(kw.get("purpose"))
        if kw.get("purpose") == "segment":
            return briefing.LlmAnswer(FAKE_ANSWER, "stop", 42)
        return briefing.LlmAnswer(json.dumps({"goal": "g", "state": "s", "progress": [],
                                              "open": []}), "stop", 42)

    monkeypatch.setattr(briefing, "call_llm", fake_llm)
    monkeypatch.setattr(briefing, "llm_configured", lambda llm: True)
    monkeypatch.setattr(ctxsum, "llm_for", lambda cfg: {"provider": "p", "model": "m"})
    led = ctxsum_store.Ledger(tmp_path / "l" / "ctxsum.sqlite")
    try:
        s = ctxsum.Summarizer(ledger=led)
        got = []

        async def hook(name, seg, cands):
            got.append((name, seg, [c["to"] for c in cands]))
        s.refgraph = hook
        seg_id = led.new_segment("s1", "src", 0, "2026-11-17T05:00:00Z", NOW)
        led.add_exchange(seg_id, "s1", "src", {"seq_start": 0, "seq_end": 1,
                                               "digest": "[user] 고쳐 줘\n[agent] 고쳤다"},
                         noise=False, now=NOW)
        led.close_segment(seg_id, "test", NOW + 1)
        out = run(s._summarize("s1", {}))
        assert out["segments"] == 1
        assert got == [("s1", seg_id, ["qa-11111111", "claunch-c1d", "claunch-zz9", "claunch-c1d", "claunch-c1d"])]
        assert calls.count("segment") == 1
    finally:
        led.close()


def test_a_scan_writes_the_graph_off_the_event_loop(graph, monkeypatch):
    """Every graph write and cursor read in a pass runs in a worker thread:
    on 2026-11-20 graph.add on the loop was ~20% of its stall samples."""
    import threading

    threads = set()
    for method in ("add", "cursor", "set_cursor", "count_unresolved"):
        real = getattr(type(graph), method)

        def spy(self, *a, _real=real, **kw):
            threads.add(threading.current_thread() is threading.main_thread())
            return _real(self, *a, **kw)

        monkeypatch.setattr(type(graph), method, spy)
    app, scanner = _app(graph)
    out = run(scanner.scan(now=NOW))
    assert out["added"]["spawn"] == 1
    assert threads == {False}


# --------------------------------------------------------------------------- #
# commit hashes of the mesh step: one batch of what it reads, answers kept
# across passes (claunch-0ephi.25)
# --------------------------------------------------------------------------- #
class _BatchSpy:
    """A commit lookup that records what is prefetched and asked."""

    def __init__(self):
        self.repos = []
        self.batches = []
        self.asked = []

    def __call__(self, raw):
        self.asked.append(raw)
        return None

    def prefetch(self, raws):
        self.batches.append(list(raws))


def _hex_msgs(tag, n, start=0, ts0=OLD):
    return [{"id": f"msg-{tag}{j:08d}", "from": "a", "ts": ts0 + j,
             "body": f"fixed in {tag}{j:06x}"} for j in range(start, start + n)]


def test_mesh_step_prefetches_the_hashes_of_exactly_the_messages_it_reads(graph, monkeypatch):
    """The resolver's batch covered the boards plus every mesh message up to a
    4,000-token cap; the board filled it, the mesh window got none of its
    55,740 tokens, and each was a ``rev-parse`` per repository (204 s of a
    225 s mesh step, live copy). Now the mesh step batches what it reads --
    the messages past its cursor -- and every hash it then asks is in it."""
    meshes = [_Mesh("m1", _hex_msgs("aa", 3)), _Mesh("m2", _hex_msgs("bb", 2))]
    app, scanner = _mesh_app(graph, meshes)
    spy = _BatchSpy()
    monkeypatch.setattr(scanner, "_commit_lookup", lambda repos: spy)
    run(scanner.scan(now=NOW))
    batched = {t for b in spy.batches for t in b}
    wanted = {f"aa{j:06x}" for j in range(3)} | {f"bb{j:06x}" for j in range(2)}
    assert wanted <= batched
    assert set(spy.asked) <= batched
    assert not batched & {f"aa{j:08d}" for j in range(3)}, \
        "a message's id is not something mesh_edges asks a commit lookup about"

    spy.batches.clear()
    spy.asked.clear()
    meshes[1].messages += _hex_msgs("bb", 1, start=2)
    run(scanner.scan(now=NOW + 1))
    batched = {t for b in spy.batches for t in b}
    earlier = rx.commit_tokens([meshes[0].messages, meshes[1].messages[:2]])
    assert "bb000002" in batched
    assert not batched & set(earlier), "messages read by the last pass are not batched again"
    assert set(spy.asked) <= {t for b in spy.batches for t in b}


def test_scanner_keeps_one_commit_lookup_while_its_repositories_stay(graph):
    app, scanner = _app(graph)
    one = scanner._commit_lookup(["/r/one"])
    assert scanner._commit_lookup(["/r/one"]) is one
    two = scanner._commit_lookup(["/r/one", "/r/two"])
    assert two is not one and two.repos == ["/r/one", "/r/two"]
