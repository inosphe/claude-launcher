"""The round number belongs to the run, not to the loop instance
(claunch-t9m6j.1).

``current_round`` used to be the iteration of the live ``rounds: true`` loop
(``iter - base``). Three things take that back to 1, or away, while the run
is still the same run:

* a forced move back into the loop after it ended makes a new instance whose
  ``iter`` starts at 1 (``_seat``);
* ``extend_loop(reset=True)`` moves ``base`` up to ``iter``;
* the loop instance is gone while the run goes on after it -- the settle of
  ``improv-worker-v2`` is the loop's ``finally``
  (claunch-cflow2-round-settle-finally-xoixk).

The plan store keys a plan by (run, round) and does not open a sealed round
again, so gate ``plan-waiting`` compared run round 1 with plan round 3 and
could not tell (claunch-t9m6j: s6451-x stood at ``plan-wait-unclear`` with no
open decision). The run now keeps its own count, ``state["round_seq"]``.
"""

from __future__ import annotations

import textwrap

import pytest

from claude_launcher.cflow2 import frontend, runtime
from claude_launcher.cflow2.store import RunStore

T0 = 1_000_000.0

#: Two rounds of ``a``, then ``s`` after the loop (where a settle would be).
TWO_ROUNDS = """\
cflow: 2
name: t
nodes:
  a: {prompt: A, force_target: true}
  s: {prompt: S}
body:
  - id: rounds
    loop: {while: "$visits.a == null or $visits.a < 2", max: 5, do: a, rounds: true}
  - s
"""

#: A round loop that never ends on its own and stops at its limit of two.
CAPPED = """\
cflow: 2
name: t
nodes:
  a: {prompt: A}
body:
  loop: {while: "true", max: 2, do: a, rounds: true}
"""


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)


class Drv:
    def __init__(self, tmp_path, src):
        self.cwd = str(tmp_path)
        self.scope = "t"
        self.st = runtime.start(frontend.compile_text(textwrap.dedent(src)),
                                cwd=self.cwd, scope=self.scope, caps={}, now=T0)

    def kw(self):
        return {"cwd": self.cwd, "scope": self.scope, "now": T0}

    def do(self, label):
        (iid,) = [t["instance"] for t in self.st["tasks"] if t["label"] == label]
        self.st = runtime.report(iid, "ok", None, **self.kw())
        return self.st

    def store(self):
        return RunStore(self.cwd, self.scope)

    def round_of(self):
        st = self.store()
        return runtime.round_of(st.load_state(), st.load_chart())


def test_the_round_counts_up_as_the_loop_turns(tmp_path):
    d = Drv(tmp_path, TWO_ROUNDS)
    assert d.st["round_now"] == 1 and d.round_of() == 1
    d.do("a")
    assert d.st["round_now"] == 2 and d.round_of() == 2
    assert d.store().load_state()["round_seq"] == 2


def test_the_run_is_still_in_its_last_round_after_the_loop_ended(tmp_path):
    """The step after the loop (a settle) reads the round the run reached,
    not ``state["round"]`` (1): a probe there gets ``CFLOW2_ROUND`` from
    ``round_of``."""
    d = Drv(tmp_path, TWO_ROUNDS)
    d.do("a")
    d.do("a")
    assert [t["label"] for t in d.st["tasks"]] == ["s"]
    assert d.st["round_now"] == 2
    assert d.round_of() == 2


def test_a_forced_move_back_into_the_loop_starts_the_next_round(tmp_path):
    """The s6451-x path: two rounds, the loop ended, a forced move to a node
    inside it. The new loop instance starts at ``iter`` 1; the run is in its
    third round."""
    d = Drv(tmp_path, TWO_ROUNDS)
    d.do("a")
    d.do("a")
    d.st = runtime.force_move("a", "one more task", **d.kw())
    assert [t["label"] for t in d.st["tasks"]] == ["a"]
    state = d.store().load_state()
    chart = d.store().load_chart()
    frames = [rec["frame"] for rec in state["inst"].values()
              if chart.node(rec["node"]).get("rounds") is True]
    assert [f["iter"] for f in frames] == [1]        # the instance is new
    assert d.st["round_now"] == 3
    assert d.round_of() == 3


def test_a_forced_move_inside_the_live_round_stays_in_that_round(tmp_path):
    """Seating the loop instance that is already live is not a new round."""
    d = Drv(tmp_path, TWO_ROUNDS)
    d.do("a")
    assert d.st["round_now"] == 2
    d.st = runtime.force_move("a", "again", **d.kw())
    assert d.st["round_now"] == 2 and d.round_of() == 2


def test_a_count_reset_does_not_take_the_round_back(tmp_path):
    """``extend_loop(reset=True)`` resets what the limit counts, not which
    round the run is in."""
    d = Drv(tmp_path, CAPPED)
    d.do("a")
    d.do("a")                                         # the limit of two
    assert d.st["round_now"] == 2
    d.st = runtime.extend_loop(None, reset=True, **d.kw())
    assert [t["label"] for t in d.st["tasks"]] == ["a"]
    assert d.st["round_now"] == 3 and d.round_of() == 3


def test_a_run_from_before_the_count_reads_its_loop_and_then_takes_over(tmp_path):
    """A state without ``round_seq`` (a run started by an older daemon) is
    read off the loop iteration as before, and the next round it starts
    continues from there instead of from 1."""
    d = Drv(tmp_path, CAPPED)
    d.do("a")                                         # round 2, live
    st = d.store()
    state = st.load_state()
    chart = st.load_chart()
    del state["round_seq"]
    assert runtime.current_round(state, chart) == 2
    # ...and with the loop gone there is nothing to read: the old answer.
    gone = dict(state, inst={})
    assert runtime.current_round(gone, chart) is None
    assert runtime.round_of(gone, chart) == state["round"] == 1

    class _R:                                         # what _round_begin reads
        pass
    r = _R()
    r.state = state
    frame = next(rec["frame"] for rec in state["inst"].values()
                 if chart.node(rec["node"]).get("rounds") is True)
    frame["iter"] += 1                                # what _loop_iterate does
    assert runtime._round_begin(r, frame) == 3
    assert state["round_seq"] == 3


def test_a_finished_run_names_no_round(tmp_path):
    """The count outlives the loop instance only while the run is live."""
    d = Drv(tmp_path, TWO_ROUNDS)
    d.do("a")
    d.do("a")
    d.do("s")
    assert d.st["status"] == "done"
    assert "round_now" not in d.st
    st = d.store()
    assert runtime.current_round(st.load_state(), st.load_chart()) is None
