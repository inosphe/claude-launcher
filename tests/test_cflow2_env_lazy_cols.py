"""``${col.<name>}`` is copied when a template reads it (claunch-1jy63.2).

The expression environment is built for every expression the clock's pass
evaluates; it used to deep-copy every collection's records each time, a third
of Cflow2Clock.scan's CPU in a replay of the live registry. These pin that the
records a template sees are unchanged and that a build no longer copies
collections nobody reads.
"""

from __future__ import annotations

import textwrap

from claude_launcher.cflow2 import collections as col_mod
from claude_launcher.cflow2 import frontend, runtime
from claude_launcher.cflow2.store import RunStore

T0 = 1_000_000.0

CHART = """
cflow: 2
name: t
collections:
  landing:
    kind: queue
    key: issue
    item: {issue: str}
    access: {push: [driver, person, daemon]}
  signals:
    kind: log
    item: {name: str}
nodes:
  a: {prompt: "queue ${col.landing}"}
  b: {prompt: B}
body: {seq: [a, b]}
"""


def _start(tmp_path):
    chart = frontend.compile_text(textwrap.dedent(CHART))
    return runtime.start(chart, cwd=str(tmp_path), scope="t", caps={}, now=T0)


def _push(tmp_path, issue):
    runtime.collection_op("push", "landing", principal="driver", session="drv",
                          item={"issue": issue}, cwd=str(tmp_path), scope="t", now=T0)


def _run(tmp_path):
    return runtime.Run.load(RunStore(str(tmp_path), "t"), T0)


def test_a_template_still_reads_the_records(tmp_path):
    _start(tmp_path)
    _push(tmp_path, "i1")
    r = _run(tmp_path)
    col = r.env(None)["col"]
    assert [rec["issue"] for rec in col["landing"]] == ["i1"]
    assert [rec["issue"] for rec in col.get("landing")] == ["i1"]
    names = sorted(r.state["collections"])
    assert "landing" in col and sorted(col) == names and len(col) == len(names)
    assert col.get("nope") is None and "nope" not in col


def test_a_build_copies_nothing_nobody_reads(tmp_path, monkeypatch):
    _start(tmp_path)
    _push(tmp_path, "i1")
    r = _run(tmp_path)
    calls = []
    real = col_mod.items
    monkeypatch.setattr(col_mod, "items", lambda *a, **k: calls.append(a) or real(*a, **k))
    for _ in range(50):
        r.env(None)
    assert calls == []
    r.env(None)["col"]["landing"]
    assert len(calls) == 1


def test_what_a_read_returns_is_a_copy(tmp_path):
    _start(tmp_path)
    _push(tmp_path, "i1")
    r = _run(tmp_path)
    got = r.env(None)["col"]["landing"]
    got[0]["issue"] = "changed"
    got.append({"issue": "x"})
    again = r.env(None)["col"]["landing"]
    assert [rec["issue"] for rec in again] == ["i1"]


def test_whole_mapping_views_see_every_collection(tmp_path):
    _start(tmp_path)
    _push(tmp_path, "i1")
    r = _run(tmp_path)
    eager = {name: col_mod.items(cs) for name, cs in r.state["collections"].items()}
    col = r.env(None)["col"]
    assert dict(col.items()) == eager
    assert col == eager


def test_the_prompt_renders_the_records(tmp_path):
    st = _start(tmp_path)
    _push(tmp_path, "i1")
    st = runtime.status(cwd=str(tmp_path), scope="t", now=T0)
    prompt = next(t["prompt"] for t in st["tasks"] if t["label"] == "a")
    assert "i1" in prompt
