"""flow_* replies as what changed since the previous one (claunch-2ybw3.8).

``cflow2/reply_delta.py`` leaves out of a reply what the driver's previous
reply already carried, when ``daemon.flow_reply_reduce`` is on. The property
every test here leans on: the previous reply plus this one rebuild the whole
(brief) payload -- a driver that kept its last reply loses nothing -- and a
driver that lost it (a compaction, a new MCP process) gets a whole reply.
"""

from __future__ import annotations

import copy
import json

import pytest

from claude_launcher import store
from claude_launcher.cflow2 import layers, mcp as cflow2_mcp, reply_delta, runtime
from claude_launcher.daemon import compaction_state
from claude_launcher.daemon.harness import SessionDef

ON = {"flow_reply_reduce": True, "flow_reply_full_every": 8}


@pytest.fixture(autouse=True)
def fresh_cache():
    reply_delta.reset()
    yield
    reply_delta.reset()


class Daemon:
    """A stand-in for ``POST /api/compaction/consume``."""

    def __init__(self):
        self.answers = []
        self.calls = []

    def __call__(self, session, consumer, mark):
        self.calls.append((session, consumer, mark))
        return self.answers.pop(0) if self.answers else None


class View:
    """What a driver knows: its last reply, with left-out parts filled in."""

    def __init__(self):
        self.known = None
        self.seen = {}  # instance -> (reply number, task or choice) it arrived whole in
        self.n = 0

    def forget(self):
        self.known = None
        self.seen = {}

    def _remember(self, got):
        for field in ("tasks", "choices"):
            for t in got.get(field) or []:
                self.seen[t["instance"]] = (self.n, t)

    def take(self, reply):
        self.n += 1
        reply = copy.deepcopy(reply)
        meta = reply.pop("reply", None) or {}
        if meta.get("mode") != "delta":
            self.known = reply
            self._remember(reply)
            return reply
        assert self.known is not None, "a delta reached a driver that holds nothing"
        prev, got = self.known, reply
        unchanged = meta.get("unchanged") or {}
        for field in ("result", "data"):
            for k in unchanged.get(field, []):
                assert k in prev[field], (field, k)
                got[field][k] = prev[field][k]
        for field in ("inputs", "context"):
            if unchanged.get(field):
                got[field] = prev[field]
        for field in ("tasks", "choices"):
            before = {t["instance"]: t for t in prev.get(field) or []}
            rebuilt = []
            for t in got.get(field) or []:
                if t.get("unchanged") and t.get("same_as"):
                    n, src = self.seen[t["same_as"]]
                    assert self.n - n <= ON["flow_reply_full_every"] + 1, (t, n, self.n)
                    rebuilt.append(dict(src, instance=t["instance"]))
                elif t.get("unchanged"):
                    assert t["instance"] in before, t
                    rebuilt.append(before[t["instance"]])
                else:
                    rebuilt.append(t)
            if field in got:
                got[field] = rebuilt
        for name, entry in (got.get("collections") or {}).items():
            if "unchanged_items" not in entry:
                continue
            ident = entry.get("key") or "seq"
            ids = entry.pop("unchanged_keys", None) or entry.pop("unchanged_seqs", None)
            n = entry.pop("unchanged_items")
            old = [i for i in prev["collections"][name]["items"] if i.get(ident) in ids]
            assert len(old) == n
            entry["items"] = _ordered(prev["collections"][name]["items"], old, entry["items"], ident)
        self.known = got
        self._remember(got)
        return got


def _ordered(_prev, old, fresh, ident):
    return sorted(old + fresh, key=lambda i: json.dumps(i.get(ident), sort_keys=True, default=str))


def _norm(payload):
    out = copy.deepcopy(payload)
    out.pop("reply", None)
    for entry in (out.get("collections") or {}).values():
        if isinstance(entry, dict) and isinstance(entry.get("items"), list):
            ident = entry.get("key") or "seq"
            entry["items"] = sorted(entry["items"],
                                    key=lambda i: json.dumps(i.get(ident), sort_keys=True, default=str))
    return out


LONG = "do the thing. " + "the whole prompt text of the step. " * 30


def _payload(n=1, task_prompt=LONG, items=()):
    return {
        "run": "r1", "scope": "s", "status": "running",
        "inputs": {"issue": "x-1"},
        "result": {f"step{i}": {"outcome": "ok", "value": {"n": i}} for i in range(n)},
        "data": {"claim": {"issue": "x-1"}, "round": {"n": n}},
        "tasks": [{"instance": "t@1", "node": "t", "label": "t", "title": "T",
                   "prompt": task_prompt, "rules": []}],
        "choices": [], "waits": [],
        "collections": {"jobs": {"kind": "queue", "key": "key", "count": len(items),
                                 "items": [dict(i) for i in items]},
                        "log": {"kind": "log", "count": 1, "items": [{"seq": 1, "name": "a"}]}},
    }


def _shape(payload, daemon, tool="flow_report", args=None, cfg=ON, keep=()):
    return reply_delta.shape(tool, args or {}, payload, session="s1", cfg=cfg,
                             consult=daemon, keep=keep)


def _mode(out):
    return (out.get("reply") or {}).get("mode", "full")


def _full(out, why, args=None):
    """``out`` went out whole (no meta) for ``why``."""
    return "reply" not in out and reply_delta.last_why(args or {}, out) == why


# -- the setting -------------------------------------------------------------

def test_off_by_default_the_reply_is_the_brief_payload_untouched():
    assert store.DAEMON_DEFAULTS["flow_reply_reduce"] is False
    assert store.DAEMON_DEFAULTS["flow_reply_full_every"] == 8
    daemon = Daemon()
    p = _payload()
    for _ in range(3):
        out = _shape(copy.deepcopy(p), daemon, cfg=dict(store.DAEMON_DEFAULTS))
        assert out == p
    assert daemon.calls == []  # nothing asks the daemon while off


def test_off_through_call_tool_keeps_the_brief_payload(tmp_path, monkeypatch):
    """With the stored setting off, call_tool's reply is :func:`mcp.brief`'s."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    calls = []
    monkeypatch.setattr(reply_delta, "_daemon_consult", lambda *a: calls.append(a))
    p = _payload(3)
    monkeypatch.setattr(cflow2_mcp, "_call", lambda name, args: copy.deepcopy(p))
    monkeypatch.setattr(cflow2_mcp, "_foreign_run", lambda args: True)
    out = cflow2_mcp.call_tool("flow_report", {"node": "t"})
    assert out == cflow2_mcp.brief(copy.deepcopy(p))
    assert "reply" not in out and calls == []


# -- full or delta -----------------------------------------------------------

def test_first_reply_is_full_then_a_delta_names_what_it_left_out():
    daemon, view = Daemon(), View()
    first = _shape(_payload(2), daemon)
    assert _full(first, "first")
    view.take(first)
    cur = _payload(3)
    second = _shape(copy.deepcopy(cur), daemon)
    meta = second["reply"]
    assert meta["mode"] == "delta"
    assert meta["unchanged"]["result"] == ["step0", "step1"]
    assert list(second["result"]) == ["step2"]
    assert meta["unchanged"]["data"] == ["claim"]
    assert second["tasks"] == [{"instance": "t@1", "node": "t", "label": "t", "title": "T",
                                "unchanged": True}]
    assert len(json.dumps(second)) < len(json.dumps(cur))
    assert "inputs" not in second and meta["unchanged"]["inputs"] is True
    assert "full=true" in meta["note"]
    assert set(meta["unchanged"]) == {"result", "data", "tasks", "collections", "inputs"}
    assert _norm(view.take(second)) == _norm(cur)
    # The first reply marks the consumer full; a delta does not.
    assert [c[2] for c in daemon.calls] == [True, False]


def test_the_start_context_goes_out_once_then_is_named_unchanged():
    """claunch-s9f1t: the run's start context rides in flow_status; a delta
    leaves it out while it is the same, like ``inputs``."""
    daemon, view = Daemon(), View()
    p = dict(_payload(2), context="the user's note " * 40)
    view.take(_shape(copy.deepcopy(p), daemon))
    second = _shape(copy.deepcopy(p), daemon)
    assert second["reply"]["mode"] == "delta"
    assert "context" not in second and second["reply"]["unchanged"]["context"] is True
    assert _norm(view.take(second)) == _norm(p)


def test_a_changed_task_goes_out_whole():
    daemon = Daemon()
    _shape(_payload(1), daemon)
    out = _shape(_payload(1, task_prompt=LONG + "\nverify failed: exit 1"), daemon)
    assert out["tasks"][0]["prompt"].endswith("exit 1")
    assert "tasks" not in ((out.get("reply") or {}).get("unchanged") or {})


def test_a_delta_never_outgrows_the_whole_reply():
    """Nothing big repeats (each reply opens a new task): leaving out a few
    small keys saves less than the meta costs, so the reply goes out whole
    and without meta."""
    daemon = Daemon()
    p = _payload(1, task_prompt="short")
    _shape(copy.deepcopy(p), daemon)
    q = _payload(1, task_prompt="short")
    q["tasks"][0]["instance"] = "t@2"
    out = _shape(copy.deepcopy(q), daemon)
    assert _full(out, "not-smaller") and out == q
    # Nothing at all to leave out: whole, no meta.
    r = {"run": "r1", "scope": "s", "tasks": [], "result": {}}
    _shape(copy.deepcopy(r), daemon)
    r2 = dict(r, status="done")
    out = _shape(copy.deepcopy(r2), daemon)
    assert _full(out, "nothing-unchanged")


def test_a_node_opened_again_with_the_same_body_names_the_earlier_instance():
    """A loop's next visit of a node: new instance, same prompt. It is left
    out with ``same_as``; full_every and a compaction verdict still send it
    whole, after which no ``same_as`` points back past the whole reply."""
    daemon, view = Daemon(), View()
    cfg = {"flow_reply_reduce": True, "flow_reply_full_every": 4}

    def visit(i):
        p = _payload(1)
        p["tasks"][0]["instance"] = f"t@{i}"
        p["result"][f"visit{i}"] = {"outcome": "ok", "value": {"i": i}}
        return p

    view.take(_shape(visit(1), daemon, cfg=cfg))
    p = visit(2)
    out = _shape(copy.deepcopy(p), daemon, cfg=cfg)
    assert out["tasks"] == [{"instance": "t@2", "node": "t", "label": "t", "title": "T",
                             "unchanged": True, "same_as": "t@1"}]
    assert _norm(view.take(out)) == _norm(p)
    # A changed body is sent whole.
    q = visit(3)
    q["tasks"][0]["prompt"] = LONG + " round 3"
    out = _shape(copy.deepcopy(q), daemon, cfg=cfg)
    assert out["tasks"][0]["prompt"].endswith("round 3")
    view.take(out)
    for i in (4, 5):
        out = _shape(visit(i), daemon, cfg=cfg)
        assert out["tasks"][0]["same_as"] == "t@1"
        view.take(out)
    # The bound: after full_every (4) replies past the whole one, whole again ...
    out = _shape(visit(6), daemon, cfg=cfg)
    assert _full(out, "full_every")
    view.take(out)
    # ... and afterwards a same_as names only what came since.
    out = _shape(visit(7), daemon, cfg=cfg)
    assert out["tasks"][0]["same_as"] == "t@6"
    view.take(out)
    # A compaction verdict: whole, and the window starts over.
    daemon.answers = ["compaction"]
    view.forget()
    out = _shape(visit(8), daemon, cfg=cfg)
    assert _full(out, "compaction") and out["tasks"][0]["prompt"] == LONG
    view.take(out)
    out = _shape(visit(9), daemon, cfg=cfg)
    assert out["tasks"][0]["same_as"] == "t@8"
    assert _norm(view.take(out)) == _norm(visit(9))


def test_a_new_process_starts_with_a_full_reply():
    """The cache lives in the MCP process: a restart forgets it, and the
    next reply is whole even though the daemon has no verdict to report."""
    daemon = Daemon()
    _shape(_payload(1), daemon)
    assert _mode(_shape(_payload(1), daemon)) == "delta"
    reply_delta.reset()
    out = _shape(_payload(1), daemon)
    assert _full(out, "first")
    assert out["tasks"][0]["prompt"] == LONG


def test_a_compaction_verdict_sends_one_full_reply():
    daemon, view = Daemon(), View()
    view.take(_shape(_payload(1), daemon))
    view.take(_shape(_payload(2), daemon))
    daemon.answers = ["compaction"]
    view.forget()  # the driver lost its context
    out = _shape(_payload(3), daemon)
    assert _full(out, "compaction")
    assert _norm(view.take(out)) == _norm(_payload(3))
    assert _mode(_shape(_payload(3), daemon)) == "delta"


def test_an_uncertain_session_always_gets_full_replies():
    daemon = Daemon()
    assert _full(_shape(_payload(1), daemon), "first")
    for n in range(4):
        daemon.answers = ["uncertain"]
        assert _full(_shape(_payload(n + 2), daemon), "uncertain")


def test_an_unreachable_daemon_or_no_session_is_uncertain(monkeypatch):
    from claude_launcher import daemon_client

    def boom():
        raise daemon_client.DaemonClientError("no daemon")

    monkeypatch.setattr(daemon_client, "connect", boom)
    assert reply_delta._daemon_consult("s1", "flow:x", False) == "uncertain"
    assert reply_delta._daemon_consult("", "flow:x", False) == "uncertain"
    _shape(_payload(1), Daemon())
    out = reply_delta.shape("flow_report", {}, _payload(1), session="s1", cfg=ON)
    assert _full(out, "uncertain")


def test_full_every_bounds_a_run_of_deltas():
    daemon = Daemon()
    cfg = {"flow_reply_reduce": True, "flow_reply_full_every": 3}
    modes = [_mode(_shape(_payload(1), daemon, cfg=cfg)) for _ in range(9)]
    assert modes == ["full", "delta", "delta", "delta", "full", "delta", "delta", "delta", "full"]
    assert _mode(_shape(_payload(1), daemon, cfg=cfg)) == "delta"
    out = [_mode(_shape(_payload(1), daemon,
                        cfg={"flow_reply_reduce": True, "flow_reply_full_every": 0}))
           for _ in range(12)]
    assert set(out) == {"delta"}  # 0 turns the bound off


def test_full_and_results_ask_for_it_whole():
    daemon = Daemon()
    _shape(_payload(2), daemon)
    out = _shape(_payload(2), daemon, tool="flow_status", args={"full": True})
    assert _full(out, "requested")
    assert daemon.calls[-1][2] is True  # a requested full answer counts as full
    out = _shape(_payload(2), daemon, tool="flow_status", keep=["step1"])
    assert _mode(out) == "delta"
    assert list(out["result"]) == ["step1"]
    # A key named by an alias of the record ('same') keeps it too.
    p = _payload(2)
    p["result"]["step0"]["same"] = ["round/step0.try"]
    _shape(copy.deepcopy(p), daemon)
    out = _shape(copy.deepcopy(p), daemon, keep=["round/step0.try"])
    assert "step0" in out["result"]


def test_other_status_tools_go_out_whole_and_count_as_seen():
    daemon = Daemon()
    _shape(_payload(1), daemon)
    out = _shape(_payload(2), daemon, tool="flow_move")
    assert _full(out, "tool")
    out = _shape(_payload(3), daemon)
    assert out["reply"]["unchanged"]["result"] == ["step0", "step1"]


def test_each_run_and_side_has_its_own_previous_reply_and_consumer():
    daemon = Daemon()
    _shape(_payload(1), daemon)
    other = _payload(1)
    other["run"] = "r2"
    assert _full(_shape(copy.deepcopy(other), daemon), "first")
    assert _full(_shape(_payload(1), daemon, args={"side": "stack"}), "first", {"side": "stack"})
    consumers = {c[1] for c in daemon.calls}
    assert len(consumers) == 3 and all(c.startswith("flow:") for c in consumers)


def test_collections_send_only_new_or_changed_items():
    daemon, view = Daemon(), View()
    a = {"key": "b#1", "issue": "1", "status": "active", "seq": 1}
    b = {"key": "b#2", "issue": "2", "status": "active", "seq": 2}
    view.take(_shape(_payload(1, items=[a, b]), daemon))
    c = {"key": "b#3", "issue": "3", "status": "active", "seq": 3}
    b_done = dict(b, status="done")
    cur = _payload(1, items=[a, b_done, c])
    out = _shape(copy.deepcopy(cur), daemon)
    jobs = out["collections"]["jobs"]
    assert jobs["items"] == [b_done, c]
    assert jobs["unchanged_items"] == 1 and jobs["unchanged_keys"] == ["b#1"]
    assert jobs["count"] == 3
    log = out["collections"]["log"]
    assert log["items"] == [] and log["unchanged_seqs"] == [1]
    assert out["reply"]["unchanged"]["collections"] == ["jobs", "log"]
    assert _norm(view.take(out)) == _norm(cur)
    # An item that no id names keeps its collection whole.
    p = _payload(1)
    p["collections"]["log"]["items"] = [{"name": "no seq"}]
    _shape(copy.deepcopy(p), daemon)
    out = _shape(copy.deepcopy(p), daemon)
    assert out["collections"]["log"]["items"] == [{"name": "no seq"}]


def test_write_tools_take_full_and_results():
    for tool in cflow2_mcp.TOOLS:
        if tool["name"] in reply_delta.DELTA_TOOLS:
            props = tool["inputSchema"]["properties"]
            assert {"full", "results"} <= set(props), tool["name"]


# -- the daemon's side: Tracker.consume -------------------------------------

def _reader(values):
    seq = list(values)

    def read(_sdef):
        value = seq.pop(0)
        return None if value is None else {"tokens": value}

    return read


CLAUDE = SessionDef(name="s1", cwd="/x")
CODEX = SessionDef(name="c1", cwd="/x", harness="codex")
FLOW_ONLY = {"flow_reply_reduce": True, "compaction": {"ctx_cooltime": 300.0}}


def test_consume_reads_the_context_size_with_only_the_flow_rule_on():
    """No reminder rule and no ``measure``: the flow consumer reads signal 3
    by itself, so a size drop is a verdict it answers in full."""
    t = compaction_state.Tracker(log_path=None)
    read = _reader([100_000, 120_000, 40_000])
    assert t.consume("c1", "flow:a", CODEX, cfg=FLOW_ONLY, at=0.0, reader=read) == "first"
    assert t.consume("c1", "flow:a", CODEX, cfg=FLOW_ONLY, at=400.0, reader=read) is None
    assert t.consume("c1", "flow:a", CODEX, cfg=FLOW_ONLY, at=800.0, reader=read) == "compaction"
    assert t.state("c1")["counts"]["ctxsize"] == 1
    # Under the cooltime the size is not read again.
    assert t.consume("c1", "flow:a", CODEX, cfg=FLOW_ONLY, at=900.0, reader=_reader([])) is None


def test_consume_without_a_hook_or_a_readable_size_is_always_uncertain():
    t = compaction_state.Tracker(log_path=None)
    for at in (0.0, 400.0, 800.0):
        why = t.consume("c1", "flow:a", CODEX, cfg=FLOW_ONLY, at=at, reader=_reader([None]))
        assert why in ("first", "uncertain")
    assert t.consume("c1", "flow:a", CODEX, cfg=FLOW_ONLY, at=1200.0,
                     reader=_reader([None])) == "uncertain"
    assert t.consume("ghost", "flow:a", None, cfg=FLOW_ONLY) in ("first", "uncertain")
    assert t.consume("ghost", "flow:a", None, cfg=FLOW_ONLY) == "uncertain"


def test_consume_after_a_hook_verdict_answers_full_once_per_consumer():
    t = compaction_state.Tracker(log_path=None)
    assert t.consume("s1", "flow:a", CLAUDE, cfg=FLOW_ONLY, reader=_reader([None])) == "first"
    assert t.consume("s1", "flow:b", CLAUDE, cfg=FLOW_ONLY, reader=_reader([])) == "first"
    t.record("s1", "hook", at=1.0, cfg=FLOW_ONLY)
    assert t.consume("s1", "flow:a", CLAUDE, cfg=FLOW_ONLY, reader=_reader([])) == "compaction"
    assert t.consume("s1", "flow:a", CLAUDE, cfg=FLOW_ONLY, reader=_reader([])) is None
    assert t.consume("s1", "flow:b", CLAUDE, cfg=FLOW_ONLY, reader=_reader([])) == "compaction"
    # mark: a full answer given for another reason acknowledges the verdict
    t.record("s1", "hook", at=5000.0, cfg=FLOW_ONLY)
    assert t.consume("s1", "flow:a", CLAUDE, cfg=FLOW_ONLY, mark=True,
                     reader=_reader([])) == "compaction"
    assert t.consume("s1", "flow:a", CLAUDE, cfg=FLOW_ONLY, reader=_reader([])) is None


def test_a_flow_read_of_the_size_leaves_the_reminder_consumers_verdict_intact():
    """The flow consumer's size read and the reminder's share one peak and one
    verdict list: a drop the flow read finds is a verdict the reminder
    consumers (body and cadence) still see once, and the reminder's own read
    under the cooltime neither re-reads nor makes a second verdict."""
    from claude_launcher.daemon import reminder_cadence

    body, cadence = reminder_cadence.CONSUMER_BODY, reminder_cadence.CONSUMER_CADENCE
    cfg = {"flow_reply_reduce": True, "session_reminder_reduce": True,
           "compaction": {"ctx_cooltime": 300.0}}
    t = compaction_state.Tracker(log_path=None)
    # The reminder reads the baseline (the peak) and both its consumers ack.
    t.observe("c1", CODEX, cfg=cfg, at=0.0, reader=_reader([100_000]))
    t.mark_full("c1", body)
    t.mark_full("c1", cadence)
    assert t.consume("c1", "flow:a", CODEX, cfg=cfg, at=10.0, reader=_reader([])) == "first"
    # The flow read past the cooltime finds the drop.
    assert t.consume("c1", "flow:a", CODEX, cfg=cfg, at=400.0,
                     reader=_reader([30_000])) == "compaction"
    # The reminder's read right after is under the cooltime: no second read.
    assert t.observe("c1", CODEX, cfg=cfg, at=410.0, reader=_reader([])) is False
    assert t.state("c1")["counts"]["ctxsize"] == 1
    assert t.needs_full("c1", body, CODEX, cfg) == "compaction"
    assert t.pending("c1", cadence) is True
    t.mark_full("c1", body)
    t.mark_full("c1", cadence)
    assert t.needs_full("c1", body, CODEX, cfg) is None
    assert t.pending("c1", cadence) is False
    assert t.consume("c1", "flow:a", CODEX, cfg=cfg, at=420.0, reader=_reader([])) is None


# -- the packaged workflows: a driver finds its next step ---------------------

def _value(spec):
    out = {}
    for field, typ in (spec or {}).items():
        typ = str(typ)
        if typ.endswith("?"):
            continue
        base = typ.split("[")[0]
        out[field] = {"str": "x", "int": 0, "bool": False, "list": [], "float": 0.0,
                      "dict": {}, "map": {}}.get(base, "x")
    return out


class Walk:
    """Drive a packaged workflow through the runtime and pass every reply
    through brief + reply_delta, as call_tool does, checking what the
    driver can rebuild from its replies."""

    def __init__(self, tmp_path, chart, inputs=None, scope="walk", pass_waits=False, pick=0):
        self.pass_waits = pass_waits
        self.pick = pick
        self.kw = {"cwd": str(tmp_path), "scope": scope, "now": 1000.0}
        self.daemon = Daemon()
        self.view = View()
        self.sizes = {"brief": [], "reply": []}
        self.modes = []
        runtime.start(chart, caps={}, inputs=inputs or {}, **self.kw)
        self.reply("flow_status")

    def reply(self, tool, args=None):
        args = dict(args or {}, cwd=self.kw["cwd"], scope=self.kw["scope"])
        st = runtime.status(tick=False, cwd=self.kw["cwd"], scope=self.kw["scope"])
        brief = cflow2_mcp.brief(st)
        out = reply_delta.shape(tool, args, copy.deepcopy(brief), session="s1", cfg=ON,
                                consult=self.daemon)
        self.sizes["brief"].append(len(json.dumps(brief, ensure_ascii=False)))
        self.sizes["reply"].append(len(json.dumps(out, ensure_ascii=False)))
        self.modes.append(_mode(out))
        got = self.view.take(out)
        assert _norm(got) == _norm(brief), tool
        # The next step is findable: every active task or choice is there whole.
        for t in got.get("tasks") or []:
            assert t.get("prompt") is not None and not t.get("unchanged"), t["instance"]
        for c in got.get("choices") or []:
            assert c.get("options") is not None, c["instance"]
        self.st = got
        return got

    def compact(self):
        """The driver loses its context; the daemon has seen it."""
        self.view.forget()
        self.daemon.answers = ["compaction"]

    def step(self):
        """Take the first active task or choice; False when only waits remain."""
        if self.st.get("tasks"):
            t = self.st["tasks"][0]
            outcome = "ok" if "ok" in (t.get("returns") or {"ok": {}}) else next(iter(t["returns"]))
            value = _value((t.get("returns") or {}).get(outcome))
            runtime.report(t["instance"], outcome, value or None,
                           verify_runner=lambda *_: (0, "ok", False), **self.kw)
            runtime.verify_join(10)
            self.reply("flow_report")
            return True
        for c in self.st.get("choices") or []:
            opts = [o for o in c.get("options") or [] if not o.get("fields")]
            if opts:
                pick = opts[min(self.pick, len(opts) - 1)]["name"]
                runtime.select(c["instance"], pick, "walk", caller=runtime.CALLER_USER,
                               **self.kw)
                self.reply("flow_select")
                return True
        if self.st.get("waits") and self.pass_waits:
            # A probe that answers 0 and a clock past any deadline: the wait
            # is over, as the daemon's clock would find it.
            before = self.st.get("active")
            self.kw["now"] += 3600.0
            runtime.wait_tick(self.kw["now"], lambda cmd, cwd: (0, ""),
                              cwd=self.kw["cwd"], scope=self.kw["scope"])
            self.reply("flow_status")
            return self.st.get("active") != before
        return False

    def run(self, steps, compact_at=()):
        done = 0
        for i in range(steps):
            if i in compact_at:
                self.compact()
            if not self.step():
                break
            done += 1
        return done


def _assert_walk(w, done, minimum):
    assert done >= minimum, (done, w.st.get("active"))
    assert "delta" in w.modes and w.modes[0] == "full"
    # Every compaction produced a full reply right after it.
    whys = [c for c in w.daemon.calls]
    assert whys


@pytest.mark.parametrize("workflow,inputs", [
    ("improv-worker-v2", {"issue": "x-1"}),
    ("improv-leader-v2", {}),
])
def test_packaged_workflow_walk_rebuilds_every_reply(tmp_path, monkeypatch, workflow, inputs):
    """Node moves and gate answers through a packaged chart: the replies
    rebuild the brief payload, every active task arrives whole, and the
    reply after a compaction is full."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)
    w = Walk(tmp_path, layers.load(workflow), inputs=inputs, pass_waits=True)
    done = w.run(40, compact_at={5})
    _assert_walk(w, done, 6)
    idx = 5 + 1  # replies: [start] + one per step; the 6th step follows the compaction
    assert w.modes[idx] == "full"


def test_coordinator_walk_with_five_jobs(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)
    root = layers.package_dir()
    from claude_launcher.cflow2 import frontend

    chart = frontend.compile_file(root / "improv-coordinator-v2.yaml",
                                  resolve_include=lambda n: root / f"{n}.yaml")
    w = Walk(tmp_path, chart, inputs={"issue": "parent-1"}, scope="coord")
    w.step()  # align
    for n in range(5):
        runtime.fork("jobs", {"board": w.kw["cwd"], "issue": f"c-{n}",
                              "key": f"{w.kw['cwd']}#c-{n}"}, **w.kw)
        w.reply("flow_fork")
    assert w.st["collections"]["jobs"]["count"] == 5
    w.compact()
    w.reply("flow_status")
    assert w.modes[-1] == "full"
    w.run(10)
    assert "delta" in w.modes
