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
from claude_launcher.cflow2 import ir, layers, mcp as cflow2_mcp, reply_delta, runtime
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
        self.texts = {}  # text_id -> the prompt it arrived with (claunch-trh9f.2)
        self.rules = {}  # text_id -> the rule text it arrived with (claunch-trh9f.10)
        self.n = 0

    def forget(self):
        self.known = None
        self.seen = {}
        self.texts = {}
        self.rules = {}

    def _restore_rules(self, got):
        """Rule texts left out (sent before, or above in this reply), in
        reply order: a text is known from the first task that carries it."""
        for field in ("tasks", "choices"):
            for t in got.get(field) or []:
                for r in t.get("rules") or []:
                    if not isinstance(r, dict) or not r.get("text_id"):
                        continue
                    how = r.pop("text_omitted", None)
                    if how is None:
                        self.rules[r["text_id"]] = r["text"]
                        continue
                    assert r["text_id"] in self.rules, ("omitted, never sent", r["text_id"], how)
                    r["text"] = self.rules[r["text_id"]]

    def _remember(self, got):
        for field in ("tasks", "choices"):
            for t in got.get(field) or []:
                self.seen[t["instance"]] = (self.n, t)
                if t.get("text_id") and isinstance(t.get("prompt"), str):
                    self.texts[t["text_id"]] = t["prompt"]

    def _restore_prompts(self, got):
        """A whole reply's omitted prompts, from the texts this driver holds."""
        for field in ("tasks", "choices"):
            for t in got.get(field) or []:
                if t.pop("prompt_omitted", False):
                    assert t["text_id"] in self.texts, ("omitted, never sent", t["text_id"])
                    t["prompt"] = self.texts[t["text_id"]]

    def take(self, reply):
        self.n += 1
        reply = copy.deepcopy(reply)
        meta = reply.pop("reply", None) or {}
        if meta.get("mode") != "delta":
            self._restore_prompts(reply)
            self._restore_rules(reply)
            self.known = reply
            self._remember(reply)
            return reply
        assert self.known is not None, "a delta reached a driver that holds nothing"
        prev, got = self.known, reply
        unchanged = meta.get("unchanged") or {}
        for field in ("result", "data"):
            if field in got:
                for k, v in list(got[field].items()):
                    if isinstance(v, dict) and set(v) == {"same_added"}:
                        assert k in prev[field], (field, k)
                        old = prev[field][k]
                        got[field][k] = dict(old, same=list(old.get("same") or []) + v["same_added"])
            for k in _names(unchanged.get(field, []), prev.get(field) or {}, got.get(field) or {}):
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
        self._restore_rules(got)
        for field, ident in (("calls", "id"), ("delegations", "id"),
                             ("landing_receipts", "request_id")):
            listed = unchanged.get(field)
            if not listed:
                continue
            before = {e[ident]: e for e in prev.get(field) or []}
            shown = {e[ident] for e in got.get(field) or []}
            for cid in _names(listed, before, shown):
                assert cid in before, (field, cid)
                got.setdefault(field, []).append(before[cid])
        for name, entry in (got.get("collections") or {}).items():
            if "unchanged_items" not in entry:
                continue
            ident = entry.get("key") or "seq"
            ids = entry.pop("unchanged_keys", None) or entry.pop("unchanged_seqs", None)
            n = entry.pop("unchanged_items")
            prev_items = prev["collections"][name]["items"]
            if isinstance(ids, dict):
                shown = {i.get(ident) for i in entry["items"]}
                gone, count = set(ids.get("removed") or []), ids["count"]
                ids = [i.get(ident) for i in prev_items
                       if i.get(ident) not in shown and i.get(ident) not in gone]
                assert len(ids) == count, (name, ids)
            old = [i for i in prev_items if i.get(ident) in ids]
            assert len(old) == n
            entry["items"] = _ordered(prev["collections"][name]["items"], old, entry["items"], ident)
        self.known = got
        self._remember(got)
        return got


def _names(listed, before, shown):
    """A ``reply.unchanged`` list as the driver reads it: the names, or for a
    ``{count, removed}`` every earlier name not shown and not removed."""
    if isinstance(listed, list):
        return listed
    assert isinstance(listed, dict), listed
    gone = set(listed.get("removed") or [])
    out = [k for k in before if k not in set(shown) and k not in gone]
    assert len(out) == listed["count"], (listed, out)
    return out


def _ordered(_prev, old, fresh, ident):
    return sorted(old + fresh, key=lambda i: json.dumps(i.get(ident), sort_keys=True, default=str))


def _norm(payload):
    out = copy.deepcopy(payload)
    out.pop("reply", None)
    for rec in (out.get("result") or {}).values():
        if isinstance(rec, dict) and isinstance(rec.get("same"), list):
            rec["same"] = sorted(rec["same"])  # a set: same_added appends
    for field in ("calls", "delegations", "landing_receipts"):
        if isinstance(out.get(field), list):
            out[field] = sorted(out[field], key=lambda e: str(e.get("id") or e.get("request_id")))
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
    # text ids go on every reply, the setting off too (claunch-trh9f.2); the
    # reply's first key is ``next`` either way (claunch-1uvx5.1)
    assert list(out)[0] == "next" and out["next"]["do"] == "report"
    assert {k: v for k, v in out.items() if k != "next"} == cflow2_mcp.brief(
        reply_delta.with_text_ids(copy.deepcopy(p)))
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


# -- finished calls and delegations, long name lists (claunch-trh9f.1) --------

def _call_entry(cid, status="returned", **kw):
    entry = {"id": cid, "instance": f"w@{cid}", "label": "work", "procedure": "p",
             "status": status, "finished": "2026-11-26T00:00:00+00:00"}
    if status == "running":
        entry.update({"scope": f"s~{cid}", "mode": "inline", "finished": None})
    else:
        entry["outcome"] = "ok"
    entry.update(kw)
    return entry


def _deleg(did, status="returned"):
    return {"id": did, "node": "n", "label": "n", "executor": "fork", "status": status,
            "receipt": f"/r/{did}.json", "started": "t0", "finished": None}


def test_the_runtime_states_the_delta_reads_are_pinned():
    assert reply_delta.CALL_OPEN == runtime.CALL_OPEN
    assert tuple(reply_delta.OPEN_DELEGATION) == tuple(runtime.OPEN_DELEGATION)


def test_finished_calls_and_delegations_go_once_open_and_changed_ones_go_whole():
    daemon, view = Daemon(), View()
    p = _payload(1)
    p["calls"] = [_call_entry("c1"), _call_entry("c2"), _call_entry("c3", status="running")]
    p["delegations"] = [_deleg("d1"), _deleg("d2", status="running")]
    view.take(_shape(copy.deepcopy(p), daemon))
    q = copy.deepcopy(p)
    q["calls"][1]["outcome"] = "fail"  # changed since the previous reply
    q["calls"].append(_call_entry("c4"))  # new, finished: the driver has not seen it
    out = _shape(copy.deepcopy(q), daemon)
    meta = out["reply"]["unchanged"]
    assert meta["calls"] == ["c1"] and meta["delegations"] == ["d1"]
    assert [c["id"] for c in out["calls"]] == ["c2", "c3", "c4"]
    assert out["calls"][1] == q["calls"][2]  # the open one is whole, every field
    assert [d["id"] for d in out["delegations"]] == ["d2"]
    assert _norm(view.take(out)) == _norm(q)
    # A running call is never left out, even when nothing about it changed.
    out = _shape(copy.deepcopy(q), daemon)
    assert "c3" not in out["reply"]["unchanged"]["calls"]
    assert [c["id"] for c in out["calls"]] == ["c3"]
    assert _norm(view.take(out)) == _norm(q)


def test_a_long_unchanged_list_is_a_count_with_what_was_removed():
    daemon, view = Daemon(), View()
    p = _payload(20)
    view.take(_shape(copy.deepcopy(p), daemon))
    q = copy.deepcopy(p)
    del q["result"]["step3"]
    q["result"]["step7"]["value"] = {"n": 70}
    q["result"]["new"] = {"outcome": "ok", "value": {"n": 99}}
    out = _shape(copy.deepcopy(q), daemon)
    listed = out["reply"]["unchanged"]["result"]
    assert listed == {"count": 18, "removed": ["step3"]}
    # A changed or new key goes out with its name and value.
    assert out["result"] == {"step7": q["result"]["step7"], "new": q["result"]["new"]}
    assert _norm(view.take(out)) == _norm(q)
    # Up to NAMES_MAX the names stay; nothing removed carries no 'removed'.
    small = _payload(reply_delta.NAMES_MAX)
    _shape(copy.deepcopy(small), daemon, args={"side": "x"})
    out = _shape(copy.deepcopy(small), daemon, args={"side": "x"})
    assert out["reply"]["unchanged"]["result"] == [f"step{i}" for i in range(reply_delta.NAMES_MAX)]
    big = _payload(reply_delta.NAMES_MAX + 1)
    _shape(copy.deepcopy(big), daemon, args={"side": "y"})
    out = _shape(copy.deepcopy(big), daemon, args={"side": "y"})
    assert out["reply"]["unchanged"]["result"] == {"count": reply_delta.NAMES_MAX + 1}


@pytest.mark.parametrize("why", ["first", "compaction", "full_every"])
def test_a_whole_reply_never_carries_a_count(why):
    """The count reads against the previous reply, so only a delta has one:
    first, a compaction verdict and full_every send everything by name."""
    cfg = {"flow_reply_reduce": True, "flow_reply_full_every": 2}
    daemon, view = Daemon(), View()
    p = _payload(20)
    p["calls"] = [_call_entry(f"c{i}") for i in range(12)]
    p["collections"]["jobs"]["items"] = [{"key": f"k{i}", "seq": i} for i in range(12)]
    if why == "first":
        out = _shape(copy.deepcopy(p), daemon, cfg=cfg)
    else:
        view.take(_shape(copy.deepcopy(p), daemon, cfg=cfg))
        if why == "compaction":
            daemon.answers = ["compaction"]
        else:
            for _ in range(2):
                assert _mode(_shape(copy.deepcopy(p), daemon, cfg=cfg)) == "delta"
        out = _shape(copy.deepcopy(p), daemon, cfg=cfg)
    assert _full(out, why) and out == p
    assert "{\"count\"" not in json.dumps(out) and "same_added" not in json.dumps(out)


def test_collection_ids_past_the_limit_are_a_count():
    """The coordinator's flow_fork: nothing changed, 31 keys and 31 seqs."""
    daemon, view = Daemon(), View()
    p = _payload(1, items=[{"key": f"b#{i}", "status": "active", "seq": i} for i in range(31)])
    p["collections"]["log"]["items"] = [{"seq": i, "name": f"e{i}"} for i in range(31)]
    view.take(_shape(copy.deepcopy(p), daemon))
    out = _shape(copy.deepcopy(p), daemon)
    jobs, log = out["collections"]["jobs"], out["collections"]["log"]
    assert jobs["unchanged_keys"] == {"count": 31} and jobs["items"] == []
    assert log["unchanged_seqs"] == {"count": 31} and log["items"] == []
    assert _norm(view.take(out)) == _norm(p)
    q = copy.deepcopy(p)
    q["collections"]["jobs"]["items"] = [i for i in q["collections"]["jobs"]["items"]
                                         if i["key"] != "b#4"]
    q["collections"]["jobs"]["items"][0]["status"] = "done"
    out = _shape(copy.deepcopy(q), daemon)
    jobs = out["collections"]["jobs"]
    assert jobs["unchanged_keys"] == {"count": 29, "removed": ["b#4"]}
    assert jobs["items"] == [q["collections"]["jobs"]["items"][0]]
    assert _norm(view.take(out)) == _norm(q)


def test_a_record_whose_same_only_grew_carries_the_added_keys():
    daemon, view = Daemon(), View()
    p = _payload(1)
    p["result"]["entry"] = {"outcome": "ok", "value": None, "same": [f"k{i}" for i in range(19)]}
    view.take(_shape(copy.deepcopy(p), daemon))
    q = copy.deepcopy(p)
    q["result"]["entry"]["same"].insert(3, "gate")
    q["result"]["entry"]["same"].append("x.else")
    out = _shape(copy.deepcopy(q), daemon)
    assert out["result"] == {"entry": {"same_added": ["gate", "x.else"]}}
    assert _norm(view.take(out)) == _norm(q)
    # A value that changed too goes out whole.
    r = copy.deepcopy(q)
    r["result"]["entry"]["same"].append("y")
    r["result"]["entry"]["value"] = {"v": 1}
    out = _shape(copy.deepcopy(r), daemon)
    assert out["result"]["entry"] == r["result"]["entry"]
    # 'results' keeps it whole.
    s2 = copy.deepcopy(r)
    s2["result"]["entry"]["same"].append("z")
    out = _shape(copy.deepcopy(s2), daemon, keep=["entry"])
    assert out["result"]["entry"] == s2["result"]["entry"]


def test_brief_keeps_a_finished_call_short_and_an_open_ones_cause_once():
    fork = {"status": "fallback", "cause": "no context left", "at": "t1", "session": "f1"}
    st = {"run": "r", "calls": [
        _call_entry("c1", scope="s~c1", mode="fork", started="t0", by="agent",
                    fork={"status": "running", "session": "f"}),
        _call_entry("c2", status="running", fork=fork,
                    fallback={"cause": "no context left", "at": "t1", "fork_session": "f1"}),
        _call_entry("c3", status="running", fork=dict(fork, cause="other"),
                    fallback={"cause": "no context left", "at": "t1"}),
    ]}
    out = cflow2_mcp.brief(copy.deepcopy(st))
    assert out["calls"][0] == {k: st["calls"][0][k] for k in
                               ("id", "instance", "label", "procedure", "status", "outcome",
                                "finished")}
    assert "cause" not in out["calls"][1]["fork"]
    assert out["calls"][1]["fallback"]["cause"] == "no context left"
    assert out["calls"][1]["scope"] == "s~c2"  # an open call keeps what drives it
    assert out["calls"][2]["fork"]["cause"] == "other"  # different: both stay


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
        brief = cflow2_mcp.brief(reply_delta.with_text_ids(st))
        out = reply_delta.shape(tool, args, copy.deepcopy(brief), session="s1", cfg=ON,
                                consult=self.daemon)
        out = reply_delta.dedupe_rules(out)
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


# -- text ids (claunch-trh9f.2) ----------------------------------------------

def _ided(n=1, task_prompt=LONG):
    return reply_delta.with_text_ids(_payload(n, task_prompt=task_prompt))


def _tid(prompt=LONG):
    return ir.text_id("T", prompt, "")


def test_every_prompted_task_carries_the_id_of_its_text():
    p = _ided()
    assert p["tasks"][0]["text_id"] == _tid()
    assert p["tasks"][0]["prompt"] == LONG
    assert reply_delta.with_text_ids({"tasks": [{"instance": "x"}]}) == {
        "tasks": [{"instance": "x"}]}  # no prompt: no id


def test_a_restart_replaces_a_text_already_sent_with_its_id():
    """The sent ids are on disk: a new MCP process (reset) still knows the
    driver holds the text, and its first whole reply leaves the prompt out."""
    daemon, view = Daemon(), View()
    first = _shape(_ided(), daemon)
    assert _full(first, "first") and first["tasks"][0]["prompt"] == LONG
    view.take(first)
    assert reply_delta.sent_path("s1").is_file()
    assert reply_delta.sent_ids("s1") == [_tid()]
    reply_delta.reset()
    out = _shape(_ided(), daemon)
    assert "prompt" not in out["tasks"][0]
    assert out["tasks"][0]["prompt_omitted"] is True
    assert out["reply"] == {"mode": "full", "why": "first", "prompt_omitted": [_tid()],
                            "note": reply_delta.ID_NOTE}
    assert _norm(view.take(out)) == _norm(_ided())


def test_a_new_text_or_a_new_session_goes_out_in_full():
    daemon = Daemon()
    _shape(_ided(), daemon)
    reply_delta.reset()
    other = LONG + " and one more line."
    out = _shape(_ided(task_prompt=other), daemon)
    assert out["tasks"][0]["prompt"] == other and "reply" not in out
    assert reply_delta.sent_ids("s1") == [_tid(), _tid(other)]
    fresh = reply_delta.shape("flow_report", {}, _ided(), session="s2", cfg=ON,
                              consult=daemon)
    assert fresh["tasks"][0]["prompt"] == LONG


def test_the_periodic_whole_reply_omits_sent_texts():
    daemon, view = Daemon(), View()
    whys = []
    for n in range(1, 11):
        out = _shape(_ided(n), daemon)
        whys.append((out.get("reply") or {}).get("why") or reply_delta.last_why({}, out))
        assert _norm(view.take(out)) == _norm(_ided(n))
    assert "full_every" in whys
    i = whys.index("full_every")
    assert whys[:i].count("first") == 1


@pytest.mark.parametrize("why", ["compaction", "uncertain", "requested"])
def test_a_whole_reply_for_a_possibly_lost_context_carries_every_prompt(why):
    daemon = Daemon()
    _shape(_ided(), daemon)
    args = {}
    if why == "requested":
        args = {"full": True}
    else:
        daemon.answers = [why]
    out = _shape(_ided(2), daemon, args=args)
    assert out["tasks"][0]["prompt"] == LONG and "reply" not in out


@pytest.mark.parametrize("why", ["compaction", "uncertain"])
def test_a_daemon_verdict_after_a_restart_outranks_first(why):
    """Right after an MCP restart the reply is whole for 'first'; a daemon
    answer of compaction or uncertain still wins and keeps every prompt."""
    daemon = Daemon()
    other = LONG + " other."
    _shape(_ided(task_prompt=other), daemon)
    _shape(_ided(), daemon)
    reply_delta.reset()
    daemon.answers = [why]
    out = _shape(_ided(), daemon)
    assert out["tasks"][0]["prompt"] == LONG and "reply" not in out
    assert reply_delta.last_why({}, out) == why
    expect = [_tid()] if why == "compaction" else [_tid(other), _tid()]
    assert reply_delta.sent_ids("s1") == expect


def test_a_compaction_forgets_the_sent_texts():
    daemon = Daemon()
    other = LONG + " other."
    _shape(_ided(task_prompt=other), daemon)
    daemon.answers = ["compaction"]
    _shape(_ided(), daemon)
    assert reply_delta.sent_ids("s1") == [_tid()]
    reply_delta.reset()
    out = _shape(_ided(task_prompt=other), daemon)
    assert out["tasks"][0]["prompt"] == other  # forgotten: whole again


def test_recall_answers_the_current_text_or_stale_id():
    p = _ided()
    out = reply_delta.recall(p, [_tid().upper(), "0123456789ab"])
    assert "run" not in out and out["of_run"] == "r1"
    hit, miss = out["recall"]
    assert hit == {"status": "recalled", "id": _tid(), "instance": "t@1", "title": "T",
                   "prompt": LONG, "done_when": None}
    assert miss["status"] == "stale_id"
    assert miss["current"] == [{"id": _tid(), "instance": "t@1", "title": "T"}]


def test_call_tool_recall_reads_without_a_tick(monkeypatch):
    seen = {}

    def status(**kw):
        seen.update(kw)
        return _payload()

    monkeypatch.setattr(cflow2_mcp, "_where_gate", lambda args: ("/w", "s", "agent"))
    monkeypatch.setattr(runtime, "status", status)
    monkeypatch.setattr(cflow2_mcp, "_call", lambda *a: pytest.fail("recall moved the run"))
    out = cflow2_mcp.call_tool("flow_status", {"recall": [_tid()]})
    assert seen["tick"] is False
    assert out["recall"][0]["prompt"] == LONG
    with pytest.raises(runtime.FlowError):
        cflow2_mcp.call_tool("flow_status", {"recall": [1]})
    schema = next(t for t in cflow2_mcp.TOOLS if t["name"] == "flow_status")
    assert "recall" in schema["inputSchema"]["properties"]
    assert "stale_id" in schema["description"] and "text_id" in schema["description"]


def test_call_tool_gives_text_ids_with_full_too(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.setattr(cflow2_mcp, "_call", lambda name, args: _payload())
    monkeypatch.setattr(cflow2_mcp, "_foreign_run", lambda args: True)
    for args in ({}, {"full": True}):
        out = cflow2_mcp.call_tool("flow_status", args)
        assert out["tasks"][0]["text_id"] == _tid(), args


def test_brief_keeps_why_a_finished_call_failed():
    st = {"run": "r", "calls": [
        _call_entry("c1", outcome="fail", value={"reason": "callee aborted", "big": "x" * 500}),
        _call_entry("c2", outcome="ok", value={"reason": "not a failure"}),
    ]}
    out = cflow2_mcp.brief(copy.deepcopy(st))
    assert out["calls"][0]["reason"] == "callee aborted"
    assert "value" not in out["calls"][0]
    assert "reason" not in out["calls"][1]


# -- rule texts (claunch-trh9f.10) -------------------------------------------

RULE_A = "rule A: " + "keep the issues apart. " * 10
RULE_B = "rule B: " + "only the leader integrates. " * 5


def _ruled_task(instance, head):
    """A task as runtime.status gives it: the compiler appended the rule
    texts to the prompt under the rules header, and lists them in 'rules'."""
    prompt = f"{head}\n\n{reply_delta.RULES_HEADER}\n{RULE_A}\n{RULE_B}\n"
    return {"instance": instance, "node": instance.split("@")[0], "label": "t",
            "title": "T", "prompt": prompt,
            "rules": [{"id": "a", "text": RULE_A}, {"id": "b", "text": RULE_B}]}


def _ruled(*heads):
    p = _payload()
    p["tasks"] = [_ruled_task(f"t{i}@{i}", h) for i, h in enumerate(heads, 1)]
    return p


def _reply(payload, daemon, args=None):
    """mcp.call_tool's order: ids, brief, shape, then once per reply."""
    p = reply_delta.with_text_ids(payload)
    p = cflow2_mcp.brief(p)
    return reply_delta.dedupe_rules(_shape(p, daemon, args=args))


def _rule_texts(out):
    return [(t["instance"], r["id"], r.get("text"), r.get("text_omitted"))
            for t in out["tasks"] for r in t.get("rules") or []]


def test_the_header_is_the_compilers():
    from claude_launcher.cflow2 import frontend, inputs
    assert reply_delta.RULES_HEADER == frontend._RULES_HEADER == inputs.RULES_HEADER


def test_rule_texts_leave_the_prompt_for_rules_with_their_own_ids():
    raw = _ruled("issue x-1: assign it.")
    out = reply_delta.with_text_ids(raw)
    task = out["tasks"][0]
    assert RULE_A not in task["prompt"] and RULE_B not in task["prompt"]
    assert reply_delta.RULES_HEADER not in task["prompt"]
    assert task["prompt"].startswith("issue x-1: assign it.\n\n")
    assert reply_delta.RULES_MARK.format(ids="a, b") in task["prompt"]
    assert "flow_rule" in task["prompt"]
    assert [(r["id"], r["text"], r["text_id"]) for r in task["rules"]] == [
        ("a", RULE_A, ir.text_id("rule", "a", RULE_A)),
        ("b", RULE_B, ir.text_id("rule", "b", RULE_B))]
    # the task's own id is of what the driver reads: the prompt without them
    assert task["text_id"] == ir.text_id("T", task["prompt"], "")
    # the payload runtime.status gave is not changed
    assert raw["tasks"][0]["prompt"].endswith(f"{RULE_A}\n{RULE_B}\n")
    assert "text_id" not in raw["tasks"][0]["rules"][0]


def test_a_rule_text_the_section_does_not_hold_word_for_word_stays():
    """Rendered differently (a ${...} filled in): that text is not cut, and
    the brief keeps marking it in_prompt; the prompt keeps every word of it."""
    raw = _ruled("head.")
    raw["tasks"][0]["rules"] = [{"id": "a", "text": RULE_A},
                                {"id": "b", "text": "rule B: ${data.x}"}]
    out = cflow2_mcp.brief(reply_delta.with_text_ids(raw))
    task = out["tasks"][0]
    assert RULE_B in task["prompt"] and RULE_A not in task["prompt"]
    # nothing matched at all: the prompt is the compiler's, unchanged
    none = _ruled("head.")
    none["tasks"][0]["rules"] = [{"id": "a", "text": "other words"}]
    kept = reply_delta.with_text_ids(none)["tasks"][0]
    assert kept["prompt"] == none["tasks"][0]["prompt"]
    lone = _ruled("head.")
    lone["tasks"][0]["rules"] = [{"id": "b", "text": RULE_B}]
    task = cflow2_mcp.brief(reply_delta.with_text_ids(lone))["tasks"][0]
    assert RULE_A in task["prompt"]  # not listed: never cut, never half cut
    assert task["prompt"].count("keep the issues apart.") == 10


def test_a_rule_text_goes_once_per_reply():
    daemon = Daemon()
    out = _reply(_ruled("issue x-1", "issue x-2", "issue x-3"), daemon)
    texts = _rule_texts(out)
    assert texts[:2] == [("t1@1", "a", RULE_A, None), ("t1@1", "b", RULE_B, None)]
    assert all(t[2] is None and t[3] == "above" for t in texts[2:])
    assert len(texts) == 6
    full = reply_delta.with_text_ids(_ruled("issue x-1", "issue x-2"))
    assert sum(1 for t in full["tasks"] for r in t["rules"] if r.get("text")) == 4


def test_a_rule_text_sent_before_goes_as_its_id():
    daemon = Daemon()
    _reply(_ruled("issue x-1"), daemon)
    out = _reply(_ruled("issue x-1", "issue x-2"), daemon)
    assert _mode(out) == "delta"
    new = out["tasks"][1]
    assert [(r["id"], r.get("text"), r["text_omitted"]) for r in new["rules"]] == [
        ("a", None, True), ("b", None, True)]
    ids = [ir.text_id("rule", "a", RULE_A), ir.text_id("rule", "b", RULE_B)]
    assert out["reply"]["rule_text_omitted"] == ids
    assert out["reply"]["rule_note"] == reply_delta.RULE_NOTE
    assert "flow_rule" in reply_delta.RULE_NOTE
    # a restart: the whole 'first' reply leaves the sent rule texts out too
    reply_delta.reset()
    again = _reply(_ruled("issue x-3"), daemon)
    assert again["reply"]["why"] == "first"
    assert again["reply"]["rule_text_omitted"] == ids
    assert all(r.get("text") is None for r in again["tasks"][0]["rules"])


def test_a_session_that_never_got_a_rule_text_gets_it_whole():
    daemon = Daemon()
    out = _reply(_ruled("issue x-1"), daemon)
    assert _full(out, "first")
    assert [r["text"] for r in out["tasks"][0]["rules"]] == [RULE_A, RULE_B]


@pytest.mark.parametrize("why", ["compaction", "uncertain", "requested"])
def test_rule_texts_go_whole_when_the_context_may_be_lost(why):
    daemon = Daemon()
    _reply(_ruled("issue x-1"), daemon)
    args = {}
    if why == "requested":
        args = {"full": True}
    else:
        daemon.answers = [why]
    p = reply_delta.with_text_ids(_ruled("issue x-1", "issue x-2"))
    if not args:
        p = cflow2_mcp.brief(p)
    out = _shape(p, daemon, args=args)
    if not args:
        out = reply_delta.dedupe_rules(out)
    assert out["tasks"][0]["rules"][0]["text"] == RULE_A
    assert "rule_text_omitted" not in (out.get("reply") or {})


def test_only_the_mcp_reply_moves_rule_texts(monkeypatch):
    """runtime.status -- what the web run panel, the CLI, routed asks and the
    journal read -- keeps the compiler's prompt; only call_tool's reply moves
    the rule texts out of it."""
    raw = _ruled("issue x-1")
    monkeypatch.setattr(cflow2_mcp, "_call", lambda name, args: copy.deepcopy(raw))
    monkeypatch.setattr(cflow2_mcp, "_foreign_run", lambda args: True)
    out = cflow2_mcp.call_tool("flow_status", {})
    assert RULE_A not in out["tasks"][0]["prompt"]
    assert out["tasks"][0]["rules"][0]["text"] == RULE_A
    assert raw["tasks"][0]["prompt"].endswith(f"{RULE_A}\n{RULE_B}\n")
    import inspect
    assert "split_rules" not in inspect.getsource(runtime)


def test_recall_finds_a_task_by_the_id_of_its_split_prompt():
    raw = _ruled("issue x-1")
    tid = reply_delta.with_text_ids(raw)["tasks"][0]["text_id"]
    got = reply_delta.recall(raw, [tid])["recall"][0]
    assert got["status"] == "recalled" and RULE_A not in got["prompt"]


# -- claunch-trh9f.11: settled records and folded choices --------------------

def _jobs(done, active):
    items = [{"key": f"d{i}", "status": "done", "evidence": "e" * 400, "seq": i}
             for i in range(done)]
    items += [{"key": f"a{i}", "status": "active", "seq": done + i} for i in range(active)]
    return {"kind": "queue", "key": "key", "count": len(items), "seq": len(items),
            "items": items, "statuses": {"done": done, "active": active},
            "settled": ["done", "deferred"]}


def _with_jobs(done, active):
    p = _payload()
    p["collections"] = {
        "jobs": _jobs(done, active),
        "registered": {"kind": "log", "count": 3, "seq": 3, "cursor": 1, "fresh": 2,
                       "items": [{"name": f"n{i}", "seq": i + 1} for i in range(3)]},
        "plain": {"kind": "queue", "key": "key", "count": 1, "items": [{"key": "p", "seq": 1}]},
    }
    return p


def test_brief_leaves_settled_records_out_and_names_them_while_few():
    out = cflow2_mcp.brief(_with_jobs(done=3, active=2))
    jobs = out["collections"]["jobs"]
    assert [i["key"] for i in jobs["items"]] == ["a0", "a1"]
    assert jobs["omitted"] == {"settled": 3, "keys": ["d0", "d1", "d2"]}
    # the counts the driver reads are the whole collection's
    assert jobs["count"] == 5 and jobs["statuses"] == {"done": 3, "active": 2}
    # a log keeps its count, seq and cursor, not its records
    log = out["collections"]["registered"]
    assert log["items"] == [] and log["omitted"] == {"records": 3}
    assert (log["count"], log["seq"], log["cursor"], log["fresh"]) == (3, 3, 1, 2)
    # a queue without a status has nothing settled
    assert out["collections"]["plain"]["items"] == [{"key": "p", "seq": 1}]
    assert "flow_collection" in out["collections_omitted"]
    assert "full=true" in out["collections_omitted"]


def test_brief_counts_settled_records_past_names_max():
    n = reply_delta.NAMES_MAX + 1
    jobs = cflow2_mcp.brief(_with_jobs(done=n, active=0))["collections"]["jobs"]
    assert jobs["items"] == [] and jobs["omitted"] == {"settled": n}


def test_brief_keeps_collections_whole_when_nothing_is_settled():
    p = _with_jobs(done=0, active=2)
    p["collections"].pop("registered")
    out = cflow2_mcp.brief(copy.deepcopy(p))
    assert out["collections"] == p["collections"] and "collections_omitted" not in out


def test_settled_records_come_back_through_full_and_flow_collection(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.setattr(reply_delta, "_daemon_consult", lambda *a: None)
    monkeypatch.setattr(cflow2_mcp, "_foreign_run", lambda args: True)
    p = _with_jobs(done=3, active=1)
    monkeypatch.setattr(cflow2_mcp, "_call", lambda name, args: copy.deepcopy(p))
    brief = cflow2_mcp.call_tool("flow_status", {})
    assert len(brief["collections"]["jobs"]["items"]) == 1
    whole = cflow2_mcp.call_tool("flow_status", {"full": True})
    assert whole["collections"] == p["collections"]
    listed = cflow2_mcp.call_tool("flow_collection", {"action": "list"})
    assert listed["collections"] == p["collections"]
    assert "collections_omitted" not in listed


def _choice(instance, issue, extra=""):
    prompt = (f"/repo / {issue}의 다음 행동을 고른다.\n" + "보드와 수신을 읽고 판정한다. " * 20
              + "\n" + extra + "완료는 보드 검사를 충족해야 한다.\n")
    return {"instance": instance, "node": "m/issue-action", "label": "issue-action",
            "prompt": prompt, "chooser": "agent", "require_reason": True,
            "options": [{"name": n, "description": f"{n} 설명 " * 5}
                        for n in ("investigate", "assign", "review", "complete")],
            "opened_at": float(instance.rsplit("@", 1)[1])}


def _choices(*issues):
    p = _payload()
    p["choices"] = [_choice(f"m/issue-action@{i}", iss) for i, iss in enumerate(issues, 1)]
    return reply_delta.with_text_ids(p)


def _unfold(out):
    """The choices as the driver reads a folded reply: each same_as one is
    its base with the prompt the diff makes."""
    by = {c["instance"]: c for c in out["choices"] if "prompt" in c}
    whole = []
    for c in out["choices"]:
        if "same_as" not in c or "prompt_diff" not in c:
            whole.append(c)
            continue
        base = by[c["same_as"]]
        lines, at = base["prompt"].splitlines(), 0
        new, pos = [], 0
        for h in c["prompt_diff"]:
            if h.startswith("@@"):
                old = h.split()[1][1:].split(",")
                start, size = int(old[0]), int(old[1]) if len(old) > 1 else 1
                start = start - 1 if size else start
                new += lines[pos:start]
                pos = start + size
            elif h.startswith("+"):
                new.append(h[1:])
        new += lines[pos:]
        tail = "\n" if base["prompt"].endswith("\n") else ""
        whole.append({**{k: v for k, v in base.items() if k not in reply_delta.FOLD_OWN},
                      **{k: c[k] for k in ("instance", "opened_at", "text_id")},
                      "prompt": "\n".join(new) + tail})
    return whole


def test_fold_choices_sends_one_prompt_and_each_instances_diff():
    p = _choices("x-1", "x-2", "x-3")
    out = reply_delta.fold_choices(copy.deepcopy(p))
    first, second, third = out["choices"]
    assert first == p["choices"][0]
    for c in (second, third):
        assert c["same_as"] == "m/issue-action@1" and "prompt" not in c and "options" not in c
        assert c["text_id"] and c["opened_at"]
    assert any("x-2" in line for line in second["prompt_diff"])
    assert "same_as" in out["choices_folded"]
    assert _unfold(out) == p["choices"]
    assert len(json.dumps(out)) < len(json.dumps(p))


def test_fold_choices_keeps_a_choice_whole_when_options_differ_or_the_diff_is_longer():
    p = _choices("x-1", "x-2")
    p["choices"][1]["options"] = p["choices"][1]["options"][:2]
    assert reply_delta.fold_choices(copy.deepcopy(p)) == p
    short = _payload()
    short["choices"] = [dict(_choice("m/issue-action@1", "x-1"), prompt="a\nb\n"),
                        dict(_choice("m/issue-action@2", "x-2"), prompt="c\nd\n")]
    assert reply_delta.fold_choices(copy.deepcopy(short)) == short


def test_a_delta_never_folds_onto_a_choice_it_left_out():
    """The base of a fold is a choice whose prompt this reply carries: the
    delta stubs an unchanged choice, so a new sibling goes out whole."""
    daemon = Daemon()
    first = _choices("x-1")
    out = reply_delta.fold_choices(_shape(copy.deepcopy(first), daemon, tool="flow_status"))
    assert "choices_folded" not in out
    cur = _choices("x-1", "x-2")
    out = reply_delta.fold_choices(_shape(copy.deepcopy(cur), daemon, tool="flow_status"))
    assert _mode(out) == "delta"
    stub, new = out["choices"]
    assert stub.get("unchanged") is True and "prompt" not in stub
    assert "prompt_diff" not in new and new["prompt"] == cur["choices"][1]["prompt"]
    # two new siblings: the first is whole, the second folds onto it
    cur3 = _choices("x-1", "x-2", "x-3")
    cur3["choices"][1]["opened_at"] = 99.0  # x-2 changed: carried again whole
    out = reply_delta.fold_choices(_shape(copy.deepcopy(cur3), daemon, tool="flow_status"))
    names = {c["instance"]: c for c in out["choices"]}
    folded = [c for c in out["choices"] if "prompt_diff" in c]
    for c in folded:
        assert "prompt" in names[c["same_as"]]


def test_a_folded_choice_is_not_recorded_as_sent_in_full():
    """A folded choice went out as a diff: after a restart (reset) the first
    whole reply sends its prompt again, or folds it again -- it never says
    the text went out in full before (claunch-trh9f.11 review)."""
    daemon = Daemon()
    p = _choices("x-1", "x-2")
    base_id, folded_id = (c["text_id"] for c in p["choices"])
    out = reply_delta.fold_choices(_shape(copy.deepcopy(p), daemon, tool="flow_status"),
                                   session="s1")
    assert out["choices"][1]["same_as"] == "m/issue-action@1"
    sent = reply_delta.sent_ids("s1")
    assert base_id in sent and folded_id not in sent
    reply_delta.reset()
    again = reply_delta.fold_choices(_shape(copy.deepcopy(p), daemon, tool="flow_status"),
                                     session="s1")
    second = again["choices"][1]
    assert second.get("prompt_omitted") is not True
    assert folded_id not in ((again.get("reply") or {}).get("prompt_omitted") or [])
    # the base's text went out before, so it is omitted and the second
    # choice is no longer folded: it goes out whole and is sent now
    assert again["choices"][0].get("prompt_omitted") is True
    assert second["prompt"] == p["choices"][1]["prompt"] and "same_as" not in second
    assert folded_id in reply_delta.sent_ids("s1")


def test_unfolding_keeps_an_id_a_whole_prompt_still_carries():
    p = _choices("x-1", "x-1")  # same prompt, so the same text id
    reply_delta.record_sent("s1", [p["choices"][0]["text_id"]])
    out = reply_delta.fold_choices(copy.deepcopy(p), session="s1")
    assert out["choices"][1]["same_as"] == "m/issue-action@1"
    assert reply_delta.sent_ids("s1") == [p["choices"][0]["text_id"]]


# -- landing receipts (claunch-trh9f.13) ---------------------------------------

def _receipt(i, status="requested", revision=0):
    return {"request_id": f"lr-{i:02d}", "owner_run": "r1", "requested_by": f"w{i}",
            "branch": f"b{i}", "tip": "a" * 40, "rows": {f"x-{i}": i}, "revision": revision,
            "ack": None, "issues": [f"x-{i}"], "queue_status": status, "complete": True,
            "target": "master", "pr_url": None, "note": None}


def _with_receipts(recs):
    p = _payload(1)
    p["landing_receipts"] = [dict(r) for r in recs]
    return p


def test_an_unchanged_receipt_is_left_out_and_a_changed_one_goes_whole():
    daemon, view = Daemon(), View()
    recs = [_receipt(i) for i in range(3)]
    view.take(_shape(_with_receipts(recs), daemon))
    recs[1] = _receipt(1, status="landed", revision=1)  # queued -> landed
    cur = _with_receipts(recs)
    out = _shape(copy.deepcopy(cur), daemon)
    assert [r["request_id"] for r in out["landing_receipts"]] == ["lr-01"]
    assert out["landing_receipts"][0]["queue_status"] == "landed"
    assert out["reply"]["unchanged"]["landing_receipts"] == ["lr-00", "lr-02"]
    assert _norm(view.take(out)) == _norm(cur)


def test_many_unchanged_receipts_are_a_count_and_the_rest_rebuilds():
    daemon, view = Daemon(), View()
    recs = [_receipt(i) for i in range(19)]
    view.take(_shape(_with_receipts(recs), daemon))
    recs = recs[1:] + [_receipt(19)]  # one settled away, one new
    cur = _with_receipts(recs)
    out = _shape(copy.deepcopy(cur), daemon)
    assert [r["request_id"] for r in out["landing_receipts"]] == ["lr-19"]
    assert out["reply"]["unchanged"]["landing_receipts"] == {"count": 18, "removed": ["lr-00"]}
    assert _norm(view.take(out)) == _norm(cur)


def test_a_whole_reply_carries_every_receipt():
    daemon = Daemon()
    recs = [_receipt(i) for i in range(5)]
    _shape(_with_receipts(recs), daemon)
    out = _shape(_with_receipts(recs), daemon, args={"full": True})
    assert len(out["landing_receipts"]) == 5 and "reply" not in out


# -- the same node's task, folded across replies (claunch-trh9f.13) -----------

ASSIGN = ("assign this issue to a member.\n" + "step line that every issue shares.\n" * 20 +
          "the issue is {issue}\nand the goal of {issue} is as filed.\n")


def _node_task(instance, issue, node="member/assign", rules=("r1",)):
    prompt = ASSIGN.format(issue=issue)
    t = {"instance": instance, "node": node, "label": "assign", "title": "Assign",
         "prompt": prompt, "done_when": "done", "returns": {"ok": {}}, "effects": ["board.write"],
         "rules": [{"id": r, "text_id": f"tid-{r}", "text": "rule text " + r} for r in rules]}
    t["text_id"] = reply_delta.text_id_of(t)
    return t


def _reply_with(tasks):
    return {"run": "r1", "scope": "s", "status": "running", "tasks": tasks, "choices": [], "waits": []}


@pytest.fixture
def sent(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUNCH_SESSION", "sess")
    monkeypatch.setattr(reply_delta, "sent_path", lambda session: tmp_path / "sent.json")


def test_a_later_task_of_the_same_node_is_a_diff_of_the_one_sent_before(sent):
    a, b = _node_task("assign@608", "x-13"), _node_task("assign@625", "x-14")
    out = reply_delta.fold_tasks(_reply_with([a]), session="s1", cfg=ON)
    assert out["tasks"][0]["prompt"] == a["prompt"]  # the first goes whole and becomes the base
    out = reply_delta.fold_tasks(_reply_with([b]), session="s1", cfg=ON)
    t = out["tasks"][0]
    assert t["same_as"] == "assign@608" and "prompt" not in t and "rules" not in t
    assert t["text_id"] == b["text_id"] and "title" not in t and "done_when" not in t
    # the driver rebuilds the prompt from the base it holds and the diff
    rebuilt = difflib_apply(a["prompt"], t["prompt_diff"])
    assert rebuilt.splitlines() == b["prompt"].splitlines()
    assert len(json.dumps(t)) < len(json.dumps(b)) / 3
    assert "tasks_folded" in out


def difflib_apply(base, diff):
    """Apply a no-context unified diff (``@@ -a,b +c,d @@``) to ``base``."""
    import re
    lines, out, pos = base.splitlines(), [], 0
    it = iter(diff)
    for line in it:
        m = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
        assert m, line
        start, count = int(m[1]), int(m[2] if m[2] is not None else 1)
        start = start if count else start + 1  # a pure insert names the line before
        out += lines[pos:start - 1]
        pos = start - 1 + count
        while True:
            nxt = next(it, None)
            if nxt is None:
                break
            if nxt.startswith("@@"):
                it = iter([nxt, *it])
                break
            if nxt.startswith("+"):
                out.append(nxt[1:])
    out += lines[pos:]
    return "\n".join(out)


def test_a_task_with_no_base_or_other_fields_stays_whole(sent):
    a = _node_task("assign@1", "x-1")
    reply_delta.fold_tasks(_reply_with([a]), session="s1", cfg=ON)
    other_node = _node_task("m@2", "x-2", node="other/node")
    other_rules = _node_task("assign@3", "x-3", rules=("r1", "r2"))
    other_session = _node_task("assign@4", "x-4")
    for t, sess in ((other_node, "s1"), (other_rules, "s1"), (other_session, "s2")):
        out = reply_delta.fold_tasks(_reply_with([t]), session=sess, cfg=ON)
        assert out["tasks"] == [t]


def test_a_folded_text_id_is_not_sent_and_recall_returns_the_prompt(sent):
    a, b = _node_task("assign@1", "x-1"), _node_task("assign@2", "x-2")
    reply_delta.record_sent("s1", [a["text_id"], b["text_id"]])
    reply_delta.fold_tasks(_reply_with([a]), session="s1", cfg=ON)
    out = reply_delta.fold_tasks(_reply_with([b]), session="s1", cfg=ON)
    assert "same_as" in out["tasks"][0]
    assert b["text_id"] not in reply_delta.sent_ids("s1") and a["text_id"] in reply_delta.sent_ids("s1")
    rec = reply_delta.recall(_reply_with([b]), [b["text_id"]])["recall"][0]
    assert rec["status"] == "recalled" and rec["prompt"] == b["prompt"]


@pytest.mark.parametrize("why", ["compaction", "uncertain", "requested"])
def test_a_verdict_that_the_context_may_be_lost_drops_the_bases(sent, why):
    a, b = _node_task("assign@1", "x-1"), _node_task("assign@2", "x-2")
    reply_delta.fold_tasks(_reply_with([a]), session="s1", cfg=ON)
    out = reply_delta.fold_tasks(_reply_with([b]), session="s1", why=why, cfg=ON)
    assert out["tasks"] == [b]
    out = reply_delta.fold_tasks(_reply_with([_node_task("assign@3", "x-3")]), session="s1", cfg=ON)
    assert out["tasks"][0]["same_as"] == "assign@2"  # b, sent whole, is the new base


def test_folding_is_off_with_the_setting_off(sent):
    a, b = _node_task("assign@1", "x-1"), _node_task("assign@2", "x-2")
    off = dict(store.DAEMON_DEFAULTS)
    reply_delta.fold_tasks(_reply_with([a]), session="s1", cfg=off)
    assert reply_delta.fold_tasks(_reply_with([b]), session="s1", cfg=off)["tasks"] == [b]


def test_two_tasks_of_one_reply_fold_onto_the_first(sent):
    a, b = _node_task("assign@1", "x-1"), _node_task("assign@2", "x-2")
    out = reply_delta.fold_tasks(_reply_with([a, b]), session="s1", cfg=ON)
    assert out["tasks"][0] == a and out["tasks"][1]["same_as"] == "assign@1"


@pytest.mark.parametrize("why", ["compaction", "uncertain"])
def test_a_verdict_on_a_tool_outside_the_delta_tools_outranks_tool(sent, why):
    """flow_move is not a delta tool (``tool``) and its consult consumes the
    verdict; the verdict must still be the stored ``why``, or fold_tasks keeps
    a base the driver lost (claunch-trh9f.13 review)."""
    daemon = Daemon()
    a, b = _node_task("assign@1", "x-1"), _node_task("assign@2", "x-2")
    other = _node_task("m@9", "x-9", node="other/node")
    out = _shape(_reply_with([a]), daemon, tool="flow_status")
    assert reply_delta.fold_tasks(out, session="s1", why=reply_delta.last_why({}, out), cfg=ON)["tasks"] == [a]
    daemon.answers = [why]
    out = _shape(_reply_with([other]), daemon, tool="flow_move")
    assert reply_delta.last_why({}, out) == why
    assert daemon.calls[-1][2] is True  # a non-delta tool still marks the verdict consumed
    out = reply_delta.fold_tasks(out, session="s1", why=reply_delta.last_why({}, out), cfg=ON)
    assert out["tasks"] == [other]
    # the base is gone: the next task of the first node goes whole
    out = _shape(_reply_with([b]), daemon, tool="flow_move")
    out = reply_delta.fold_tasks(out, session="s1", why=reply_delta.last_why({}, out), cfg=ON)
    assert out["tasks"] == [b]


def test_a_compaction_verdict_on_a_non_delta_tool_forgets_the_sent_texts():
    daemon = Daemon()
    other = LONG + " other."
    _shape(_ided(task_prompt=other), daemon, tool="flow_status")
    assert reply_delta.sent_ids("s1") == [_tid(other)]
    daemon.answers = ["compaction"]
    _shape(_ided(), daemon, tool="flow_move")
    assert reply_delta.sent_ids("s1") == [_tid()]  # the old id is gone, this reply's is recorded
