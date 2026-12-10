"""claunch-tb1ux: the rebrief of a session driving a ``milestone-*`` v2 run
names where to pick it up -- the run and its inputs, the scope the worker
holds, the called scope run's params and base, and the open task with its
prompt's first paragraph. A session without such a run gets nothing.
"""

from __future__ import annotations

import textwrap
import time
from types import SimpleNamespace

import pytest

from claude_launcher.cflow2 import executors, frontend, runtime
from claude_launcher.daemon import rebrief

T0 = float(int(time.time()))

WORKER = """
    cflow: 2
    name: milestone-worker-t
    inputs:
      issue: {type: string}
      spec: {type: string}
    data:
      scope: {issue: m-1.3, spec: s1, branch: integ, head: abc123}
    nodes:
      scope: {prompt: S, calls: [scope-t]}
    body: scope
"""

SCOPE_PROC = """
cflow: 2
name: scope-t
kind: procedure
params:
  issue: {type: str, required: true}
  head: {type: str, required: true}
returns:
  ok: {}
nodes:
  rebase:
    prompt: move the base
    returns:
      ok: {base_sha: str}
  build:
    title: 구현
    prompt: |
      범위 ${params.issue} 를 구현한다.

      둘째 단락은 블록에 실리지 않는다.
body:
  - rebase
  - build
  - {return: ok, value: {}}
"""


@pytest.fixture(autouse=True)
def _no_dispatcher(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    executors.register(None)
    yield
    executors.register(None)


def _sdef(tmp_path):
    return SimpleNamespace(name="w1", cwd=str(tmp_path))


def _worker(tmp_path):
    v2 = tmp_path / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True)
    (v2 / "scope-t.yaml").write_text(SCOPE_PROC, encoding="utf-8")
    chart = frontend.compile_text(textwrap.dedent(WORKER))
    runtime.start(chart, cwd=str(tmp_path), scope="w1", caps={}, now=T0,
                  inputs={"issue": "m-1.3", "spec": "s1"})
    called = runtime.call("scope-t", "scope", {"issue": "m-1.3", "head": "abc123"},
                          cwd=str(tmp_path), scope="w1", now=T0)
    return called["called"]["scope"]


def test_the_block_names_the_scope_base_and_open_task(tmp_path):
    callee = _worker(tmp_path)
    runtime.report("rebase", "ok", {"base_sha": "def456"}, cwd=str(tmp_path),
                   scope=callee, now=T0 + 1)
    block = rebrief._milestone_section(_sdef(tmp_path))
    assert "# claunch cflow2: your milestone run" in block
    assert "run: " in block and "(milestone-worker-t, " in block
    assert "inputs: issue=m-1.3, spec=s1" in block
    assert "scope: issue=m-1.3, spec=s1, branch=integ, head=abc123" in block
    assert f"called: {callee} (scope-t); params: head=abc123, issue=m-1.3" in block
    assert "base: def456" in block
    assert "task: build@" in block and "-- 구현" in block
    assert "범위 m-1.3 를 구현한다." in block
    assert "둘째 단락" not in block
    assert f"flow_status (scope {callee})" in block


def test_before_the_rebase_there_is_no_base_line(tmp_path):
    _worker(tmp_path)
    block = rebrief._milestone_section(_sdef(tmp_path))
    assert "base:" not in block and "task: rebase@" in block


def test_a_run_of_another_workflow_or_none_says_nothing(tmp_path):
    assert rebrief._milestone_section(_sdef(tmp_path)) == ""
    chart = frontend.compile_text("cflow: 2\nname: improv-t\nnodes: {a: {prompt: A}}\nbody: a\n")
    runtime.start(chart, cwd=str(tmp_path), scope="w1", caps={}, now=T0)
    assert rebrief._milestone_section(_sdef(tmp_path)) == ""


def test_the_block_stays_well_under_the_rebrief_budget(tmp_path):
    _worker(tmp_path)
    assert len(rebrief._milestone_section(_sdef(tmp_path))) < rebrief.BLOCK_LIMIT // 4
