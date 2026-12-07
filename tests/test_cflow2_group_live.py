"""cflow v2 group ``limit_counts: live`` (claunch-z6uif): the limit counts the
running members, a finished member leaves the run state for a tally (the
journal keeps its ``with`` and result) together with the finished calls it
made, and the group settles off that tally as it would off the member list.
A group without the key keeps today's meaning."""

from __future__ import annotations

import textwrap

import pytest

from claude_launcher.cflow2 import frontend, ir, runtime
from claude_launcher.cflow2.store import RunStore

T0 = 1_000_000.0

QUICK = """
cflow: 2
name: quick
kind: procedure
returns:
  ok: {n: int}
body:
  - {return: ok, value: {n: 3}}
"""


def _chart(limit=2, counts="live", settle=None, calls=False):
    group = {"name": "g", "run": "sub", "limit": limit, "do": "a"}
    if counts is not None:
        group["limit_counts"] = counts
    if settle:
        group["settle"] = settle
    keys = ", ".join(f"{k}: {v}" for k, v in group.items())
    work = '{prompt: "w ${params.n}", calls: [quick]}' if calls else '{prompt: "w ${params.n}"}'
    return textwrap.dedent(f"""
        cflow: 2
        name: t
        nodes:
          a: {{prompt: A}}
        procedures:
          sub:
            params: {{n: {{}}}}
            nodes:
              w: {work}
            body: w
        body:
          group: {{{keys}}}
    """)


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)
    v2 = tmp_path / "proj" / ".claunch" / "workflows" / "v2"
    v2.mkdir(parents=True)
    (v2 / "quick.yaml").write_text(textwrap.dedent(QUICK), encoding="utf-8")


class Run:
    def __init__(self, tmp_path, text, scope="t"):
        self.cwd = str(tmp_path / "proj")
        self.scope = scope
        chart = frontend.compile_text(text)
        self.st = runtime.start(chart, cwd=self.cwd, scope=scope, caps={}, driver=scope, now=T0)

    def kw(self):
        return {"cwd": self.cwd, "scope": self.scope, "now": T0}

    def fork(self, n):
        self.st = runtime.fork("g", {"n": n}, **self.kw())
        return self.st["forked"]["member"]

    def status(self):
        self.st = runtime.status(cwd=self.cwd, scope=self.scope, now=T0, tick=False)
        return self.st

    def task(self, prompt):
        self.status()
        return next(t["instance"] for t in self.st["tasks"] if t.get("prompt") == prompt)

    def finish(self, n, outcome="ok", call=False):
        iid = self.task(f"w {n}")
        if call:
            runtime.call("quick", iid, None, **self.kw())
        self.st = runtime.report(iid, outcome, None, **self.kw())

    def end_do(self):
        self.st = runtime.report(self.task("A"), "ok", None, **self.kw())

    def state(self):
        return RunStore(self.cwd, self.scope).load_state()

    def frame(self):
        st = self.state()
        return next(i["frame"] for i in st["inst"].values() if "members" in i["frame"])

    def group(self):
        self.status()
        return next(g for g in self.st["groups"] if g["name"] == "g")

    def events(self, name):
        return [e for e in runtime.journal(cwd=self.cwd, scope=self.scope) if e["event"] == name]


def test_live_group_frees_the_place_of_a_finished_member(tmp_path):
    r = Run(tmp_path, _chart(limit=2))
    r.fork(1)
    r.fork(2)
    assert r.group()["can_fork"] is False
    with pytest.raises(runtime.FlowError, match="limit of 2 running members"):
        r.fork(3)
    r.finish(1)
    g = r.group()
    assert (g["can_fork"], g["live"], g["finished"], g["limit_counts"]) == (True, 1, 1, "live")
    r.fork(3)
    with pytest.raises(runtime.FlowError, match="limit of 2 running members"):
        r.fork(4)
    # past the limit in total, never above it running
    r.finish(2)
    r.finish(3)
    r.fork(4)
    r.fork(5)
    assert r.group()["live"] == 2


def test_group_without_the_key_still_counts_every_member(tmp_path):
    r = Run(tmp_path, _chart(limit=2, counts=None))
    r.fork(1)
    r.fork(2)
    r.finish(1)
    g = r.group()
    assert g["can_fork"] is False and "live" not in g
    with pytest.raises(runtime.FlowError, match="limit of 2 members"):
        r.fork(3)
    # and its frame keeps the finished member
    assert len(r.frame()["members"]) == 2 and len(r.frame()["results"]) == 1


def test_explicit_all_is_the_old_meaning(tmp_path):
    r = Run(tmp_path, _chart(limit=1, counts="all"))
    r.fork(1)
    r.finish(1)
    with pytest.raises(runtime.FlowError, match="limit of 1 members"):
        r.fork(2)


def test_a_finished_member_leaves_the_state_and_stays_in_the_journal(tmp_path):
    r = Run(tmp_path, _chart(limit=3))
    m1 = r.fork(1)
    r.fork(2)
    r.finish(1, "fail")
    frame = r.frame()
    assert [m["with"] for m in frame["members"]] == [{"n": 2}]
    assert frame["results"] == {} and frame["order"] == []
    assert frame["tally"] == {"count": 1, "ok": 0, "outcomes": {"fail": 1},
                              "first": "fail", "first_bad": "fail"}
    done = r.events("group_member_done")
    assert [(e["member"], e["args"], e["outcome"]) for e in done] == [(m1, {"n": 1}, "fail")]


SEQUENCES = [["ok", "fail", "ok"], ["fail", "fail"], ["ok", "ok"], ["fail", "ok"], []]


@pytest.mark.parametrize("settle", ["all", "allSettled", "race", "any", "quorum:2"])
@pytest.mark.parametrize("seq", SEQUENCES)
def test_live_group_settles_like_the_member_list(tmp_path, settle, seq):
    outcomes = {}
    for counts in (None, "live"):
        r = Run(tmp_path, _chart(limit=8, counts=counts, settle=settle),
                scope=f"t{counts or 'all'}")
        for n in range(len(seq)):
            r.fork(n)
        r.end_do()
        for n, out in enumerate(seq):
            if r.st.get("status") == "done":
                break  # 'all' fails fast is not a group thing; keep the order
            r.finish(n, out)
        st = r.state()
        outcomes[counts] = (st["status"], st.get("outcome"))
        if counts == "live":
            settled = r.events("group_settled")[-1]
            assert settled["members"] == len(seq)
            assert st["value"]["members"] == [] and st["value"]["settled"]["count"] == len(seq)
    assert outcomes["live"] == outcomes[None]


def test_member_calls_are_dropped_and_ids_never_repeat(tmp_path):
    r = Run(tmp_path, _chart(limit=2, calls=True))
    r.fork(1)
    r.fork(2)
    r.finish(1, call=True)
    st = r.state()
    assert st["calls"] == {} and st["calls_seq"] == 1
    assert [e["calls"] for e in r.events("calls_pruned")] == [["c1"]]
    # the journal still has the call
    assert [e["call"] for e in r.events("call_returned")] == ["c1"]
    r.finish(2, call=True)
    assert r.state()["calls_seq"] == 2
    assert [e["call"] for e in r.events("call_started")] == ["c1", "c2"]
    assert r.state()["calls"] == {}


def test_open_calls_of_a_running_member_are_kept(tmp_path):
    r = Run(tmp_path, _chart(limit=2, calls=True))
    r.fork(1)
    r.fork(2)
    iid = r.task("w 2")
    runtime.call("quick", iid, None, **r.kw())
    r.finish(1)
    # member 2 is still running: its returned call stays until it finishes
    assert list(r.state()["calls"]) == ["c1"]
    assert r.state()["calls"]["c1"]["member"]


def test_calls_outside_a_live_group_are_kept(tmp_path):
    r = Run(tmp_path, _chart(limit=2, counts=None, calls=True))
    r.fork(1)
    r.finish(1, call=True)
    assert list(r.state()["calls"]) == ["c1"]
    assert "member" not in r.state()["calls"]["c1"]


ASYNC_MEMBER = """
cflow: 2
name: t
nodes:
  a: {prompt: A}
procedures:
  sub:
    params: {n: {}}
    body:
      - timeout:
          seconds: 30
          do:
            - {invoke: {procedure: probe, with: {target: x}, async: h}}
            - {await: {of: [h]}}
body:
  group: {name: g, run: sub, limit: 2, limit_counts: live, do: a}
"""


def test_an_async_call_left_open_by_a_finished_member_is_kept_and_stopped(tmp_path, monkeypatch):
    """A live member that ends while its async invoke still runs in a fork
    (its timeout left the block, which cancels the handle) is folded, but the
    call record stays: the clock reads it to stop the fork copy, and its
    aborted callee leaves it as it is (claunch-z6uif, review i3)."""
    from test_cflow2_invoke import PROBE, _clock, _scan

    v2 = tmp_path / "proj" / ".claunch" / "workflows" / "v2"
    (v2 / "probe.yaml").write_text(textwrap.dedent(PROBE), encoding="utf-8")
    k = _clock(tmp_path, monkeypatch)
    k.clock.scan(now=T0)
    r = Run(tmp_path, ASYNC_MEMBER, scope="w1")
    r.fork(1)
    _scan(k, 3, T0 + 1)
    rec = r.state()["calls"]["c1"]
    assert (rec["handle"], rec["fork"]["status"], bool(rec["member"])) == ("h", "running", True)
    runtime.status(cwd=r.cwd, scope=r.scope, now=T0 + 40)  # the member's timeout ends it
    assert r.frame()["tally"]["outcomes"] == {"timeout": 1} and r.frame()["members"] == []
    rec = r.state()["calls"]["c1"]
    assert (rec["status"], rec["fork"]["stop"]) == ("cancelled", "requested")
    assert r.events("calls_pruned") == []
    _scan(k, 1, T0 + 41)
    assert k.killed == [("w1", "w1-qf1")]
    # the callee run was aborted with it: a late report is refused there, and
    # the next tick of the calling run reads the kept record without error
    nested = rec["nested"]["scope"]
    with pytest.raises(runtime.FlowError, match="aborted"):
        runtime.report("look", "ok", {"found": "late"}, cwd=r.cwd, scope=nested, now=T0 + 42)
    runtime.status(cwd=r.cwd, scope=r.scope, now=T0 + 43)
    assert r.state()["calls"]["c1"]["status"] == "cancelled"


SYNC_MEMBER = """
cflow: 2
name: t
nodes:
  a: {prompt: A}
  after: {prompt: AFTER}
procedures:
  sub:
    params: {n: {}}
    body:
      - timeout:
          seconds: 30
          do:
            - {invoke: {procedure: probe, with: {target: x}}}
          ELSE
body:
  group: {name: g, run: sub, limit: 2, limit_counts: live, do: a}
"""


def _sync_member(tmp_path, monkeypatch, then=""):
    """A live member whose synchronous invoke runs in a fork copy when its
    timeout leaves the block: the call is cancelled with ``stop: requested``
    (no handle). ``then`` is the timeout's ``else`` (empty: the member ends)."""
    from test_cflow2_invoke import PROBE, _clock, _scan

    v2 = tmp_path / "proj" / ".claunch" / "workflows" / "v2"
    (v2 / "probe.yaml").write_text(textwrap.dedent(PROBE), encoding="utf-8")
    k = _clock(tmp_path, monkeypatch)
    k.clock.scan(now=T0)
    text = SYNC_MEMBER.replace("ELSE", f"else: {then}" if then else "")
    r = Run(tmp_path, text, scope="w1")
    r.fork(1)
    _scan(k, 3, T0 + 1)
    rec = r.state()["calls"]["c1"]
    assert (rec.get("handle"), rec["fork"]["status"], bool(rec["member"])) == (None, "running", True)
    runtime.status(cwd=r.cwd, scope=r.scope, now=T0 + 40)  # the timeout cancels the call
    return k, r, _scan


def test_a_cancelled_sync_fork_of_a_finished_member_is_stopped_then_dropped(tmp_path, monkeypatch):
    """The member's timeout cancels its synchronous fork call and ends the
    member in the same move: the fold keeps the record until the clock has
    stopped the copy (it reads ``calls`` for that), and the stop drops it
    (claunch-z6uif, review @ e1432e097)."""
    k, r, scan = _sync_member(tmp_path, monkeypatch)
    assert r.frame()["tally"]["outcomes"] == {"timeout": 1} and r.frame()["members"] == []
    rec = r.state()["calls"]["c1"]
    assert (rec["status"], rec["fork"]["stop"]) == ("cancelled", "requested")
    assert r.events("calls_pruned") == []
    scan(k, 1, T0 + 41)
    assert k.killed == [("w1", "w1-qf1")]
    assert r.state()["calls"] == {}
    assert [e["calls"] for e in r.events("calls_pruned")] == [["c1"]]


def test_a_cancelled_sync_fork_of_a_running_member_stays_after_the_stop(tmp_path, monkeypatch):
    """The same cancel inside a member that goes on (the timeout's ``else``):
    the stop leaves its record, which goes when the member is folded."""
    k, r, scan = _sync_member(tmp_path, monkeypatch, then="after")
    assert len(r.frame()["members"]) == 1
    scan(k, 1, T0 + 41)
    assert k.killed == [("w1", "w1-qf1")]
    rec = r.state()["calls"]["c1"]
    assert (rec["status"], rec["fork"]["stop"]) == ("cancelled", "sent")
    assert r.events("calls_pruned") == []
    r.st = runtime.report(r.task("AFTER"), "ok", None, **r.kw())
    assert r.frame()["members"] == [] and r.state()["calls"] == {}


def test_call_ids_continue_after_the_highest_in_a_state_without_a_counter():
    state = {"calls": {f"c{n}": {} for n in (1, 2, 17)}}
    assert runtime._next_call_id(state) == "c18"
    assert state["calls_seq"] == 18
    assert runtime._next_call_id({"calls": {}}) == "c1"
    assert runtime._next_call_id({}) == "c1"
    # a counter, once there, wins over what calls holds
    assert runtime._next_call_id({"calls": {"c1": {}}, "calls_seq": 40}) == "c41"


def test_a_frame_from_before_the_key_is_folded_by_the_first_fork(tmp_path):
    """A running run whose definition gained ``limit_counts: live`` still has
    finished members in its frame: they are not counted, and the first fork
    folds them into the tally (claunch-z6uif, parent review 1)."""
    r = Run(tmp_path, _chart(limit=2))
    m1 = r.fork(1)
    m2 = r.fork(2)
    store = RunStore(r.cwd, r.scope)
    with store.lock():
        st = store.load_state()
        gid, frame = next((k, i["frame"]) for k, i in st["inst"].items() if "members" in i["frame"])
        # the old shape: m1 finished, still listed, nothing tallied; m2 gone too
        frame["results"] = {m1: {"outcome": "ok", "value": {"x": 1}},
                            "sub.old@1": {"outcome": "fail", "value": None}}
        frame["order"] = ["sub.old@1", m1]
        frame["members"] = [{"instance": "sub.old@1", "with": {"n": 0}}] + frame["members"]
        frame.pop("tally", None)
        store.save_state(st)
    g = r.group()
    assert g["live"] == 1 and g["can_fork"] is True and g["finished"] == 2
    r.fork(3)
    frame = r.frame()
    assert [m["instance"] for m in frame["members"]][0] == m2
    assert frame["results"] == {}
    assert frame["tally"]["count"] == 2 and frame["tally"]["first"] == "fail"
    assert {e["member"] for e in r.events("group_member_done")} == {"sub.old@1", m1}


def test_frontend_takes_live_and_all_and_refuses_others():
    live = frontend.compile_text(_chart(counts="live"))
    group = next(n for n in live.nodes.values() if n.type == ir.T_GROUP)
    assert group.get("limit_counts") == "live"
    plain = frontend.compile_text(_chart(counts=None))
    group = next(n for n in plain.nodes.values() if n.type == ir.T_GROUP)
    assert "limit_counts" not in group.props
    with pytest.raises(frontend.FrontendError, match="limit_counts"):
        frontend.compile_text(_chart(counts="done"))
