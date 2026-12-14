"""The daemon's cflow2 run cache across restarts (claunch-l2jh0.1).

The run index's slots and the definition sweep's verdicts are kept in
``run-cache.sqlite3`` and reused only while the run file (and, for a verdict,
the definition files and the compiler code) are what they were. A run written
outside the daemon is posted to it (``cflow2/write_notice``).
"""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
import time
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import request_context
from claude_launcher.cflow2 import runtime, write_notice
from claude_launcher.cflow2 import store as cflow2_store
from claude_launcher.daemon import api as api_mod
from claude_launcher.daemon import cflow2_definition, cflow_clock, run_cache, run_index

from test_cflow2_definition_sweep import EDITED, _fake_session, _live_run, _project
from test_run_event_clock_index import _report, _start


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    # Old files are identified by their stat alone, as on a quiet daemon.
    monkeypatch.setattr(cflow_clock, "_RACY_NS", -1)
    cflow2_definition.clear()
    write_notice.reset()
    yield
    cflow2_definition.clear()
    write_notice.reset()


@pytest.fixture
def cache(tmp_path):
    c = run_cache.RunCache(tmp_path / "run-cache.sqlite3")
    yield c
    c.close()


def _slot(index, cwd, scope):
    [slot] = [s for s in index.slots(cwd) if cflow2_store.session_of(s.scope) == scope]
    return slot


# -- the run index ----------------------------------------------------------


def test_a_restarted_index_takes_an_unchanged_run_from_the_cache(tmp_path, cache):
    cwd = str(tmp_path / "co")
    (tmp_path / "co").mkdir()
    _start(cwd, "w0")
    first = cflow_clock._V2Index(cache=cache)
    before = _slot(first, cwd, "w0")
    assert first.loads == 1

    again = cflow_clock._V2Index(cache=cache)      # the next daemon start
    after = _slot(again, cwd, "w0")
    assert again.loads == 0 and again.seeded == 1
    assert after.fields() == before.fields()
    assert after.rail is None and after.st.scope == before.st.scope


def test_slots_from_other_index_code_are_read_again(tmp_path, monkeypatch, cache):
    """settle, driver and driver_parent_remote are computed from the state:
    a row written by other slot code is not evidence of this build's values."""
    cwd = str(tmp_path / "co")
    (tmp_path / "co").mkdir()
    _start(cwd, "w0")
    _slot(cflow_clock._V2Index(cache=cache), cwd, "w0")
    monkeypatch.setattr(run_cache, "_slot_code_stamp", "another build")
    again = cflow_clock._V2Index(cache=cache)
    _slot(again, cwd, "w0")
    assert again.loads == 1 and again.seeded == 0
    then = cflow_clock._V2Index(cache=cache)       # rewritten under this build
    _slot(then, cwd, "w0")
    assert then.loads == 0 and then.seeded == 1


def test_a_cache_file_without_the_code_column_reuses_nothing(tmp_path):
    path = tmp_path / "old.sqlite3"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE index_slots (dir TEXT NOT NULL, scope TEXT NOT NULL, "
                "ident TEXT NOT NULL, fields TEXT NOT NULL, at REAL NOT NULL, "
                "PRIMARY KEY (dir, scope))")
    con.execute("INSERT INTO index_slots VALUES ('d', 's', '(1,)', '{}', ?)",
                (time.time(),))
    con.commit()
    con.close()
    old = run_cache.RunCache(path)
    try:
        assert old.index_rows() == {}
    finally:
        old.close()


def test_a_run_written_since_is_read_again(tmp_path, cache):
    cwd = str(tmp_path / "co")
    (tmp_path / "co").mkdir()
    st = _start(cwd, "w0")
    before = _slot(cflow_clock._V2Index(cache=cache), cwd, "w0")
    _report(cwd, "w0", st, "intake")
    again = cflow_clock._V2Index(cache=cache)
    after = _slot(again, cwd, "w0")
    assert again.loads == 1 and again.seeded == 0
    assert after.run_id == before.run_id


def test_a_run_gone_from_its_directory_leaves_the_cache(tmp_path, cache):
    cwd = str(tmp_path / "co")
    (tmp_path / "co").mkdir()
    _start(cwd, "w0")
    _start(cwd, "w1")
    cflow_clock._V2Index(cache=cache).slots(cwd)
    assert len(cache.index_rows()) == 2
    shutil.rmtree(cflow2_store.RunStore(cwd, "w1").dir)
    cflow_clock._V2Index(cache=cache).slots(cwd)
    assert [k[1] for k in cache.index_rows()] == [cflow2_store.normalize_scope("w0")]


def test_a_row_from_other_code_is_read_from_the_run(tmp_path, cache):
    cwd = str(tmp_path / "co")
    (tmp_path / "co").mkdir()
    _start(cwd, "w0")
    cflow_clock._V2Index(cache=cache).slots(cwd)
    [(key, (ident, _))] = cache.index_rows().items()
    cache.put_index([(key[0], key[1], ident, {"run_id": "x"})])
    again = cflow_clock._V2Index(cache=cache)
    assert _slot(again, cwd, "w0").run_id != "x" and again.loads == 1


def test_the_daemon_install_passes_the_cache(tmp_path):
    manager = SimpleNamespace(_sessions={})
    c = run_cache.install(tmp_path / "rc.sqlite3")
    index = run_index.install(manager, cache=c)
    assert index.cache is c


# -- the definition sweep ---------------------------------------------------


def _counting_checks(monkeypatch):
    calls = []
    real = runtime.definition_check

    def counted(**kw):
        calls.append(kw)
        return real(**kw)
    monkeypatch.setattr(runtime, "definition_check", counted)
    return calls


def test_the_next_start_reuses_an_unchanged_verdict(tmp_path, monkeypatch, cache):
    d = _project(tmp_path, monkeypatch)
    _live_run(d)
    (d / ".claunch" / "workflows" / "v2" / "live.yaml").write_text(EDITED, encoding="utf-8")
    mgr = SimpleNamespace(list=lambda: [_fake_session("s1", d, "running")])
    calls = _counting_checks(monkeypatch)
    first = cflow2_definition.sweep(mgr, cache)
    assert first["reused"] == 0 and len(calls) == 1
    cflow2_definition.clear()

    second = cflow2_definition.sweep(mgr, cache)
    assert len(calls) == 1 and second["reused"] == 1
    assert second["needs_update"] == first["needs_update"]
    assert cflow2_definition.verdict(str(d), "s1@main")["state"] == "differs"


def test_an_edited_definition_is_checked_again(tmp_path, monkeypatch, cache):
    d = _project(tmp_path, monkeypatch)
    _live_run(d)
    mgr = SimpleNamespace(list=lambda: [_fake_session("s1", d, "running")])
    calls = _counting_checks(monkeypatch)
    assert cflow2_definition.sweep(mgr, cache)["unchanged"] == 1
    (d / ".claunch" / "workflows" / "v2" / "live.yaml").write_text(EDITED, encoding="utf-8")
    out = cflow2_definition.sweep(mgr, cache)
    assert len(calls) == 2 and out["reused"] == 0
    assert [r["session"] for r in out["needs_update"]] == ["s1"]


def test_a_written_run_is_checked_again(tmp_path, monkeypatch, cache):
    d = _project(tmp_path, monkeypatch)
    _live_run(d)
    mgr = SimpleNamespace(list=lambda: [_fake_session("s1", d, "running")])
    calls = _counting_checks(monkeypatch)
    cflow2_definition.sweep(mgr, cache)
    st = runtime.status(cwd=str(d), scope="s1")
    inst = [t["instance"] for t in st["tasks"] if t["label"] == "two"][0]
    runtime.report(inst, "ok", None, cwd=str(d), scope="s1")   # the run finishes
    out = cflow2_definition.sweep(mgr, cache)
    # Read again (not reused): now finished, so no definition check either.
    assert out["reused"] == 0 and out["eligible"] == 0 and len(calls) == 1


def test_other_compiler_code_is_checked_again(tmp_path, monkeypatch, cache):
    d = _project(tmp_path, monkeypatch)
    _live_run(d)
    mgr = SimpleNamespace(list=lambda: [_fake_session("s1", d, "running")])
    calls = _counting_checks(monkeypatch)
    cflow2_definition.sweep(mgr, cache)
    monkeypatch.setattr(run_cache, "_code_stamp", "another build")
    assert cflow2_definition.sweep(mgr, cache)["reused"] == 0 and len(calls) == 2


def test_a_finished_run_is_kept_as_not_live_without_reading_it(tmp_path, monkeypatch, cache):
    d = _project(tmp_path, monkeypatch)
    _live_run(d)
    st = runtime.status(cwd=str(d), scope="s1")
    inst = [t["instance"] for t in st["tasks"] if t["label"] == "two"][0]
    runtime.report(inst, "ok", None, cwd=str(d), scope="s1")
    mgr = SimpleNamespace(list=lambda: [_fake_session("s1", d, "running")])
    assert cflow2_definition.sweep(mgr, cache)["eligible"] == 0
    reads = []
    real = cflow2_store.RunStore.load_state
    monkeypatch.setattr(cflow2_store.RunStore, "load_state",
                        lambda self, *a, **k: reads.append(self.scope) or real(self, *a, **k))
    out = cflow2_definition.sweep(mgr, cache)
    assert out["reused"] == 1 and out["eligible"] == 0 and reads == []


# -- the notice from outside the daemon ------------------------------------


def _fake_daemon(monkeypatch, posts, fail=False):
    from claude_launcher import daemon_client
    from claude_launcher.daemon import paths, runtime_state

    monkeypatch.setattr(runtime_state, "read_daemon_json",
                        lambda: {"host": "127.0.0.1", "port": 1})
    paths.token_file().parent.mkdir(parents=True, exist_ok=True)
    paths.token_file().write_text("tok", encoding="utf-8")

    def request(self, method, path, body=None, **kw):
        if fail:
            raise OSError("refused")
        posts.append((method, path, body, kw.get("timeout")))
        return {"indexed": True}
    monkeypatch.setattr(daemon_client.DaemonClient, "request", request)


def test_a_run_written_outside_the_daemon_is_posted_once(tmp_path, monkeypatch):
    monkeypatch.delenv(write_notice.OFF_ENV, raising=False)
    posts = []
    _fake_daemon(monkeypatch, posts)
    cwd = str(tmp_path)
    st = _start(cwd, "w0")
    _report(cwd, "w0", st, "intake")          # a second write within REPEAT
    assert len(posts) == 1
    method, path, body, timeout = posts[0]
    assert (method, path, timeout) == ("POST", write_notice.PATH, write_notice.TIMEOUT)
    assert body["scope"] == cflow2_store.normalize_scope("w0")
    assert body["cwd"] == str(cflow2_store.resolve_cwd(cwd))


def test_the_daemon_posts_nothing_to_itself(tmp_path, monkeypatch):
    posts = []
    _fake_daemon(monkeypatch, posts)
    monkeypatch.setattr(request_context, "_mode", request_context.DAEMON)
    _start(str(tmp_path), "w0")
    assert posts == []


def test_a_failed_post_quiets_the_process(tmp_path, monkeypatch):
    posts = []
    _fake_daemon(monkeypatch, posts, fail=True)
    assert write_notice.notify(tmp_path, "a@main") is False
    _fake_daemon(monkeypatch, posts)
    assert write_notice.notify(tmp_path, "b@main") is False and posts == []


def test_the_endpoint_marks_the_run_for_the_next_pass(tmp_path):
    index = run_index.install(SimpleNamespace(_sessions={}))
    app = web.Application()
    app.router.add_post("/api/cflow2/run-written", api_mod.h_cflow2_run_written)

    async def run():
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            ok = await client.post("/api/cflow2/run-written",
                                   json={"cwd": str(tmp_path), "scope": "s1@main"})
            bad = await client.post("/api/cflow2/run-written", json={"scope": "s1"})
            return ok.status, await ok.json(), bad.status
        finally:
            await client.close()

    status, body, bad = asyncio.run(run())
    assert (status, body, bad) == (200, {"indexed": True}, 400)
    assert (str(cflow2_store.resolve_cwd(str(tmp_path))), "s1@main") in index._dirty


# -- the boot order (claunch-l2jh0.4) ----------------------------------------


def _serve_lines():
    """Line numbers, inside ``daemon.__main__._serve``, of the cache install
    and of the statement that marks the boot ``ready``."""
    import ast
    import inspect

    from claude_launcher.daemon import __main__ as main_mod

    tree = ast.parse(inspect.getsource(main_mod))
    [serve] = [n for n in ast.walk(tree)
               if isinstance(n, ast.AsyncFunctionDef) and n.name == "_serve"]
    installs, ready = [], []
    for node in ast.walk(serve):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "install"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "run_cache"):
            installs.append(node.lineno)
        if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
                and node.value.value == "ready"):
            ready.append(node.lineno)
    return installs, ready


def test_the_cache_is_open_before_the_boot_says_ready():
    # The definition sweep starts as soon as the boot reads ``ready`` and
    # takes ``run_cache.current()`` then. An install after that line ran the
    # sweep of every start without a cache: nothing was reused or kept
    # (live run-cache.sqlite3 held 0 verdicts after the 2026-12-12 start).
    installs, ready = _serve_lines()
    assert installs and ready
    assert max(installs) < min(ready), (installs, ready)


def test_a_sweep_without_a_cache_says_so(tmp_path, monkeypatch, caplog):
    d = _project(tmp_path, monkeypatch)
    _live_run(d)
    mgr = SimpleNamespace(list=lambda: [_fake_session("s1", d, "running")])
    run_cache.uninstall()
    with caplog.at_level("WARNING", logger=cflow2_definition.log.name):
        out = cflow2_definition.sweep(mgr)
    assert out["unchanged"] == 1 and out["reused"] == 0
    assert any("no run cache" in r.getMessage() for r in caplog.records)


# -- what a kept verdict depends on (claunch-l2jh0.4) -----------------------
#
# A kept verdict is reused only while everything that compiles the run's
# definition is as it was. Each case below starts a live run, sweeps once
# (the answer is kept), changes ONE input the compile reads, and sweeps
# again: the slot must be measured again (not reused), and the answer must be
# the one a sweep without any cache gives -- a stale "same" would leave the
# person without the update notice. The control changes nothing and must
# reuse.

import os  # noqa: E402

from claude_launcher import prompt_packs  # noqa: E402
from claude_launcher.cflow2 import layers  # noqa: E402

from test_cflow2_definition_sweep import BASE, T0  # noqa: E402

PROC = "cflow: 2\nname: helper\nkind: procedure\nnodes:\n  h: {prompt: HELP}\nbody: [h]\n"
WITH_CALL = ("cflow: 2\nname: live\nnodes:\n  one: {prompt: ONE}\n  two: {prompt: TWO}\n"
             "body:\n  seq: [one, {call: helper}, two]\n")
LAYOUT = ("layout: demo.l\nversion: 1\ntitle: L1\nblocks:\n"
          "  - type: declaration_table\n    title: T\n")
WITH_LAYOUT = BASE.replace("name: live\n", "name: live\nlayout: demo.l@1\n")
PACK = "---\ntitle: demo\n---\n## Demo\n\n### Receipt {#receipt}\n\nQuote the receipt path.\n"
WITH_PACK = BASE.replace("{prompt: TWO}", "{prompt: '${pack:demo-policy#receipt}'}")


def _v2(d):
    return d / ".claunch" / "workflows" / "v2"


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _start_chart(d, chart):
    st = runtime.start(chart, cwd=str(d), scope="s1", caps={}, now=T0)
    inst = [t["instance"] for t in st["tasks"] if t["label"] == "one"][0]
    runtime.report(inst, "ok", None, cwd=str(d), scope="s1", now=T0)


def _case_global_edit(d, tmp_path):
    (_v2(d) / "live.yaml").unlink()
    _write(layers.global_dir() / "live.yaml", BASE)
    _live_run(d)
    return lambda: _write(layers.global_dir() / "live.yaml", EDITED)


def _case_project_shadows_global(d, tmp_path):
    (_v2(d) / "live.yaml").unlink()
    _write(layers.global_dir() / "live.yaml", BASE)
    _live_run(d)
    return lambda: _write(_v2(d) / "live.yaml", EDITED)


def _case_project_removed(d, tmp_path):
    _write(layers.global_dir() / "live.yaml", EDITED)
    _live_run(d)                                     # project BASE wins
    return lambda: (_v2(d) / "live.yaml").unlink()   # global EDITED now


def _case_called_procedure(d, tmp_path):
    _write(_v2(d) / "live.yaml", WITH_CALL)
    _write(_v2(d) / "helper.yaml", PROC)
    _live_run(d)
    return lambda: _write(_v2(d) / "helper.yaml", PROC.replace("HELP", "HELP MORE"))


def _case_layout(d, tmp_path):
    _write(_v2(d) / "live.yaml", WITH_LAYOUT)
    _write(_v2(d) / "layouts" / "demo.l.yaml", LAYOUT)
    _live_run(d)
    return lambda: _write(_v2(d) / "layouts" / "demo.l.yaml",
                          LAYOUT.replace("title: L1", "title: L2 longer"))


def _case_workspace_pack(d, tmp_path):
    _write(_v2(d) / "live.yaml", WITH_PACK)
    pack = prompt_packs.install_dir(d) / "demo-policy.md"
    _write(pack, PACK)
    _live_run(d)
    return lambda: _write(pack, PACK.replace("receipt path", "receipt path, always"))


def _case_shipped_pack(d, tmp_path):
    _write(_v2(d) / "live.yaml", WITH_PACK)
    pack = layers.shipped_pack_dir() / "demo-policy.md"
    _write(pack, PACK)
    _live_run(d)
    return lambda: _write(pack, PACK.replace("receipt path", "receipt path, always"))


def _case_generated_file(d, tmp_path):
    # Named apart from the layers, as a generated procedure is
    # (``<session>-<issue>``): ``current_chart`` tries the name first.
    gen = d / cflow2_store.BASE_DIR / "generated" / "child.yaml"
    _write(gen, BASE.replace("name: live", "name: s1-child"))
    rel = str(gen.relative_to(d))
    _start_chart(d, runtime.load_definition(rel, str(d)))
    st = runtime.RunStore(str(d), "s1")
    assert any("generated" in r for r in runtime._definition_refs(st.load_state()))
    return lambda: _write(gen, EDITED.replace("name: live", "name: s1-child"))


CHANGES = {
    "global layer edited": _case_global_edit,
    "project layer added over the global one": _case_project_shadows_global,
    "project layer removed, the global one shows": _case_project_removed,
    "called procedure edited": _case_called_procedure,
    "layout edited": _case_layout,
    "workspace prompt pack edited": _case_workspace_pack,
    "shipped prompt pack edited": _case_shipped_pack,
    "generated definition edited": _case_generated_file,
}


def _fresh_answer(mgr):
    """What a sweep with no cache answers now (the reference)."""
    cflow2_definition.clear()
    layers._COMPILED.clear()
    out = cflow2_definition.sweep(mgr, cache=_NoCache())
    return out, cflow2_definition.verdict(*_slot_key(mgr))


class _NoCache:
    """A cache that never holds anything: ``sweep(cache=None)`` would take
    the daemon's (``run_cache.current()``)."""

    def verdict(self, *a):
        return None

    def put_verdict(self, *a):
        return None


def _slot_key(mgr):
    [sess] = mgr.list()
    return (sess.sdef.cwd, cflow2_store.normalize_scope(sess.sdef.name))


def _bump(paths):
    """Push mtimes forward so a same-tick rewrite cannot hide (the stamp is
    stat-based; this measures the dependency, not the clock)."""
    for p in paths:
        if p.exists():
            st = p.stat()
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))


@pytest.fixture
def shipped(tmp_path, monkeypatch):
    d = tmp_path / "shipped-packs"
    d.mkdir()
    monkeypatch.setattr(prompt_packs, "PACKAGE_DIR", d)
    monkeypatch.setattr(layers, "shipped_pack_dir", lambda: d)
    return d


@pytest.mark.parametrize("change", sorted(CHANGES))
def test_a_kept_verdict_is_measured_again_after(change, tmp_path, monkeypatch, cache, shipped):
    d = _project(tmp_path, monkeypatch)
    mutate = CHANGES[change](d, tmp_path)
    mgr = SimpleNamespace(list=lambda: [_fake_session("s1", d, "running")])
    first = cflow2_definition.sweep(mgr, cache)
    assert first["unchanged"] == 1, first          # the run starts on its definition
    before = set(p for p in tmp_path.rglob("*") if p.is_file())

    mutate()
    _bump(set(p for p in tmp_path.rglob("*") if p.is_file()) - before)
    cflow2_definition.clear()
    again = cflow2_definition.sweep(mgr, cache)
    kept = cflow2_definition.verdict(*_slot_key(mgr))

    fresh, reference = _fresh_answer(mgr)
    assert again["reused"] == 0, change
    assert reference["state"] in ("differs", "mismatch"), (change, reference)
    assert kept["state"] == reference["state"]
    assert again["needs_update"] == fresh["needs_update"]


def test_a_kept_verdict_is_reused_when_nothing_changed(tmp_path, monkeypatch, cache, shipped):
    d = _project(tmp_path, monkeypatch)
    _live_run(d)
    mgr = SimpleNamespace(list=lambda: [_fake_session("s1", d, "running")])
    cflow2_definition.sweep(mgr, cache)
    cflow2_definition.clear()
    again = cflow2_definition.sweep(mgr, cache)
    kept = cflow2_definition.verdict(*_slot_key(mgr))
    fresh, reference = _fresh_answer(mgr)
    assert again["reused"] == 1
    assert kept == reference and again["needs_update"] == fresh["needs_update"]
