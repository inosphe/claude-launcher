"""``run #N``: a run's number among the runs of its session slot, whatever
workflow each one ran (claunch-m2fcu).

``round`` counts the rounds of one run and restarts at 1 with every run, so a
session that started several runs one after another still read ``round 1``.
The number is stored on the run when it starts (``state["session_run"]``) and
shown first in ``flow_status``, ``claunch cflow2 status`` and the rail.
"""

from __future__ import annotations

import textwrap

import pytest

from claude_launcher import cli_cflow2
from claude_launcher.cflow2 import frontend, runtime
from claude_launcher.cflow2.store import RunStore

T0 = 1_000_000.0

ONE = """\
cflow: 2
name: {name}
nodes:
  a: {{prompt: A}}
body: a
"""


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)


def _start(tmp_path, name):
    chart = frontend.compile_text(textwrap.dedent(ONE.format(name=name)))
    return runtime.start(chart, cwd=str(tmp_path), scope="t", caps={}, now=T0)


def _finish(tmp_path):
    kw = {"cwd": str(tmp_path), "scope": "t", "now": T0}
    (task,) = runtime.status(**kw)["tasks"]
    runtime.report(task["instance"], "ok", None, **kw)
    runtime.archive(cwd=str(tmp_path), scope="t")


def test_runs_of_different_workflows_count_on_in_one_slot(tmp_path):
    seen = []
    for name in ("alpha", "beta", "alpha"):
        st = _start(tmp_path, name)
        seen.append((st["workflow"], st["session_run"]))
        _finish(tmp_path)
    assert seen == [("alpha", 1), ("beta", 2), ("alpha", 3)]


def test_the_number_is_the_first_field_and_leaves_the_round_alone(tmp_path):
    _start(tmp_path, "alpha")
    _finish(tmp_path)
    st = _start(tmp_path, "beta")
    assert next(iter(st)) == "session_run" and st["session_run"] == 2
    assert st["round"] == 1


def test_a_run_without_the_stored_number_reads_the_next_free_one(tmp_path):
    _start(tmp_path, "alpha")
    _finish(tmp_path)
    _start(tmp_path, "beta")
    store = RunStore(str(tmp_path), "t")
    state = store.load_state()
    state.pop("session_run")
    store.save_state(state)
    assert runtime.status(cwd=str(tmp_path), scope="t", now=T0)["session_run"] == 2


def test_the_cli_status_line_starts_with_the_number(tmp_path, capsys):
    _start(tmp_path, "alpha")
    _finish(tmp_path)
    st = _start(tmp_path, "beta")
    cli_cflow2._print_status(st, False)
    assert capsys.readouterr().out.startswith("run #2 beta [")
