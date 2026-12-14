"""What the definition check counts as a changed definition (claunch-l2jh0.5).

A live run's snapshot is the chart the compiler wrote at start. When a later
compiler learns a new key it writes that key with its default into every
chart it compiles (``hold_key: None``/``limit_hold: None`` on each loop,
``criteria: []`` on each ask, ``options``/``group``/``wide``/``round_reset``/
``lock`` on each input, ``rounds`` from ``None`` to ``False``), while the
snapshot written before lacks it. Compared raw, the daemon-start sweep read
every live run as ``differs`` after each such compiler change although no
definition file had changed.

Measured on /home/yusanghyun/works/claunch (2026-12-14): compiling each live
run's definition from the package tree of its start time with the current
compiler reproduced 48 of 50 snapshots once unset entries were dropped, and
none of them raw. At master, 8 of 62 live runs read ``differs`` only because of
those keys.

The cases below start a run from a snapshot shaped as the older compiler wrote
it (the keys above removed) and check the verdict against the current compile
of the same file: no edit reads ``same``; an edit to the file, a called
procedure or a value a definition sets reads ``differs``; and a verdict kept by
the run cache (claunch-l2jh0.4) is not reused across either change.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from claude_launcher.cflow2 import frontend, ir, layers, runtime
from claude_launcher.cflow2.store import RunStore
from claude_launcher.daemon import cflow2_definition, run_cache

from test_cflow2_definition_sweep import _fake_session, _project

T0 = 1_000_000.0

SRC = """\
cflow: 2
name: live
inputs:
  mode: {type: string, default: a, set_by: [user]}
nodes:
  one: {prompt: ONE}
  gate: {prompt: GATE, ask: {prompt: "allow"}}
  two: {prompt: TWO}
body:
  seq:
    - one
    - id: again
      loop: {while: "true", max: 3, do: gate}
    - two
"""

WITH_CALL = SRC.replace("    - two\n", "    - {call: helper}\n    - two\n")
PROC = "cflow: 2\nname: helper\nkind: procedure\nnodes:\n  h: {prompt: HELP}\nbody: [h]\n"

#: Edits a person makes to the definition file; each must read ``differs``.
EDITS = {
    "prompt reworded": SRC.replace("{prompt: TWO}", "{prompt: TWO MORE}"),
    "input default changed": SRC.replace("default: a,", "default: b,"),
    "input set_by emptied": SRC.replace(", set_by: [user]", ""),
    "ask made urgent": SRC.replace('ask: {prompt: "allow"}', 'ask: {prompt: "allow", urgent: true}'),
    "loop max raised": SRC.replace("max: 3", "max: 4"),
    "step added": SRC.replace("    - two\n", "    - two\n    - three\n").replace(
        "  two: {prompt: TWO}\n", "  two: {prompt: TWO}\n  three: {prompt: THREE}\n"),
}

#: The keys the compiler added with defaults between the sampled runs' start
#: and 2026-12-14 (f12a08ce2 loop.limit_hold/hold_key, c3480afe1 input
#: round_reset/lock, the ask ``criteria`` and input ``options``/``group``/
#: ``wide`` keys, ``rounds`` defaulting to ``False``).
LOOP_NEW = ("limit_hold", "hold_key")
ASK_NEW = ("criteria",)
INPUT_NEW = ("options", "group", "wide", "round_reset", "lock")


def _older_compiler(chart: ir.Chart) -> ir.Chart:
    """``chart`` as a compiler before those keys wrote it."""
    data = chart.to_dict()
    for node in data["nodes"].values():
        if node.get("type") == ir.T_LOOP:
            for key in LOOP_NEW:
                node.pop(key, None)
            node["rounds"] = None
        if isinstance(node.get("ask"), dict):
            for key in ASK_NEW:
                node["ask"].pop(key, None)
    for spec in ((data.get("meta") or {}).get("inputs") or {}).values():
        for key in INPUT_NEW:
            spec.pop(key, None)
    return ir.Chart.from_dict(data)


def _v2(d):
    return d / ".claunch" / "workflows" / "v2"


def _write(path, text):
    """Write ``text`` and move the mtime forward, so a same-tick rewrite is
    still a change to the stat-based cache stamp."""
    path.parent.mkdir(parents=True, exist_ok=True)
    old = path.stat().st_mtime_ns if path.exists() else None
    path.write_text(text, encoding="utf-8")
    if old is not None:
        os.utime(path, ns=(old, old + 10_000_000))


def _start_old(d, scope="s1"):
    """A live run whose snapshot an older compiler wrote."""
    layers._COMPILED.clear()
    chart = _older_compiler(layers.load("live", str(d)))
    st = runtime.start(chart, cwd=str(d), scope=scope, caps={}, now=T0)
    inst = [t["instance"] for t in st["tasks"] if t["label"] == "one"][0]
    runtime.report(inst, "ok", None, cwd=str(d), scope=scope, now=T0)
    return RunStore(str(d), scope)


def _check(d, scope="s1"):
    layers._COMPILED.clear()
    return runtime.definition_check(cwd=str(d), scope=scope, now=T0)


@pytest.fixture(autouse=True)
def _clean():
    cflow2_definition.clear()
    layers._COMPILED.clear()
    yield
    cflow2_definition.clear()
    layers._COMPILED.clear()


@pytest.fixture
def cache(tmp_path):
    c = run_cache.RunCache(tmp_path / "run-cache.sqlite3")
    yield c
    c.close()


# -- the verdict ------------------------------------------------------------


def test_the_snapshot_really_lacks_what_the_current_compiler_writes(tmp_path, monkeypatch):
    # The premise of the cases below: compared raw, the two charts differ.
    d = _project(tmp_path, monkeypatch, src=SRC)
    st = _start_old(d)
    snap = st.load_chart().to_dict()
    fresh = layers.load("live", str(d)).to_dict()
    for data in (snap, fresh):
        data.pop("source", None)
        for node in data["nodes"].values():
            node.pop("src", None)
    assert snap != fresh
    assert "hold_key" in fresh["nodes"]["again"] and "hold_key" not in snap["nodes"]["again"]
    assert fresh["nodes"]["again"]["rounds"] is False and snap["nodes"]["again"]["rounds"] is None


def test_keys_a_newer_compiler_writes_with_defaults_are_not_a_change(tmp_path, monkeypatch):
    d = _project(tmp_path, monkeypatch, src=SRC)
    _start_old(d)
    found = _check(d)
    assert found["state"] == "same", found


def test_applying_over_such_a_snapshot_is_already_current(tmp_path, monkeypatch):
    d = _project(tmp_path, monkeypatch, src=SRC)
    _start_old(d)
    out = runtime.update_definition(cwd=str(d), scope="s1", now=T0)
    assert out["applied"] is False and out["before"] == out["after"]


@pytest.mark.parametrize("edit", sorted(EDITS))
def test_an_edited_definition_still_differs_over_such_a_snapshot(edit, tmp_path, monkeypatch):
    d = _project(tmp_path, monkeypatch, src=SRC)
    _start_old(d)
    _write(_v2(d) / "live.yaml", EDITS[edit])
    found = _check(d)
    assert found["state"] in ("differs", "mismatch"), (edit, found)
    assert found["snapshot"] != found["current"]


def test_an_edited_called_procedure_still_differs(tmp_path, monkeypatch):
    d = _project(tmp_path, monkeypatch, src=WITH_CALL)
    _write(_v2(d) / "helper.yaml", PROC)
    _start_old(d)
    assert _check(d)["state"] == "same"
    _write(_v2(d) / "helper.yaml", PROC.replace("HELP", "HELP MORE"))
    assert _check(d)["state"] in ("differs", "mismatch")


def test_a_value_set_to_true_or_a_non_empty_list_is_counted():
    base = frontend.compile_text("cflow: 2\nname: x\nnodes:\n  a: {prompt: P}\nbody: [a]\n")
    digest = runtime.chart_digest(base)
    for key, value in (("urgent", True), ("paths", ["x"]), ("max", 0), ("prompt2", "")):
        other = base.to_dict()
        other["nodes"]["a"][key] = value
        assert runtime.chart_digest(ir.Chart.from_dict(other)) != digest, key
    for key, value in (("urgent", False), ("paths", []), ("hold", None), ("ask", {})):
        other = base.to_dict()
        other["nodes"]["a"][key] = value
        assert runtime.chart_digest(ir.Chart.from_dict(other)) == digest, key


# -- the kept verdict (claunch-l2jh0.4) -------------------------------------


def _mgr(d):
    return SimpleNamespace(list=lambda: [_fake_session("s1", d, "running")])


def _raw_digest(chart):
    """``chart_digest`` as it was before claunch-l2jh0.5: unset entries kept."""
    import hashlib
    import json

    data = chart.to_dict()
    data.pop("source", None)
    for node in data["nodes"].values():
        node.pop("src", None)
    text = json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_a_differs_kept_by_the_older_digest_is_not_reused(tmp_path, monkeypatch, cache):
    d = _project(tmp_path, monkeypatch, src=SRC)
    _start_old(d)
    mgr = _mgr(d)
    # A daemon on the code before this fix answered "differs" and kept it.
    with monkeypatch.context() as m:
        m.setattr(runtime, "chart_digest", _raw_digest)
        m.setattr(run_cache, "_code_stamp", "the build before claunch-l2jh0.5")
        first = cflow2_definition.sweep(mgr, cache)
    assert [r["session"] for r in first["needs_update"]] == ["s1"]
    cflow2_definition.clear()

    # This code: the kept answer is from other compiler code, so it is measured.
    monkeypatch.setattr(run_cache, "_code_stamp", "the build with claunch-l2jh0.5")
    again = cflow2_definition.sweep(mgr, cache)
    assert again["reused"] == 0 and again["needs_update"] == [] and again["unchanged"] == 1
    assert cflow2_definition.verdict(str(d), "s1@main")["state"] == "same"


def test_a_kept_same_is_measured_again_after_a_real_edit(tmp_path, monkeypatch, cache):
    d = _project(tmp_path, monkeypatch, src=SRC)
    _start_old(d)
    mgr = _mgr(d)
    first = cflow2_definition.sweep(mgr, cache)
    assert first["unchanged"] == 1 and first["needs_update"] == []
    cflow2_definition.clear()

    _write(_v2(d) / "live.yaml", EDITS["prompt reworded"])
    again = cflow2_definition.sweep(mgr, cache)
    assert again["reused"] == 0
    assert [r["session"] for r in again["needs_update"]] == ["s1"]
    assert cflow2_definition.verdict(str(d), "s1@main")["state"] == "differs"


def test_a_kept_same_is_measured_again_after_a_called_procedure_edit(tmp_path, monkeypatch,
                                                                     cache):
    d = _project(tmp_path, monkeypatch, src=WITH_CALL)
    _write(_v2(d) / "helper.yaml", PROC)
    _start_old(d)
    mgr = _mgr(d)
    assert cflow2_definition.sweep(mgr, cache)["unchanged"] == 1
    cflow2_definition.clear()

    _write(_v2(d) / "helper.yaml", PROC.replace("HELP", "HELP MORE"))
    again = cflow2_definition.sweep(mgr, cache)
    assert again["reused"] == 0 and [r["session"] for r in again["needs_update"]] == ["s1"]


def test_a_kept_same_is_reused_while_nothing_changed(tmp_path, monkeypatch, cache):
    d = _project(tmp_path, monkeypatch, src=SRC)
    _start_old(d)
    mgr = _mgr(d)
    cflow2_definition.sweep(mgr, cache)
    cflow2_definition.clear()
    again = cflow2_definition.sweep(mgr, cache)
    assert again["reused"] == 1 and again["unchanged"] == 1 and again["needs_update"] == []
    assert cflow2_definition.verdict(str(d), "s1@main")["state"] == "same"
