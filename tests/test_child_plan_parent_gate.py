"""A child's plan under its parent's accept (claunch-pubfq).

- the run's expression environment carries ``session: {driver, parent}``,
  so a step that exists only for a delegated run sits in a cond;
- ``improv-worker-v2`` stands ``parent-plan-accept`` before the user's gate
  only when the run has a parent;
- the parent asks a PERSON to move the child's run back to plan
  (``request_child_move``): the parent cannot grant it, the child cannot
  withdraw it, only the parent withdraws it;
- the parent-child thread: the store's ``open_for_parent`` and the
  ``/api/threads/parent-channel`` route (ancestors only);
- the parent is told of the child's plan changes and the user's picks.
"""

from __future__ import annotations

import asyncio
import textwrap
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.cflow2 import frontend, runtime
from claude_launcher.daemon import plan_api, threads_api
from claude_launcher.plan import store as P
from claude_launcher.threads import store as S

T0 = 1_000_000.0


@pytest.fixture(autouse=True)
def _no_session(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CLAUNCH_SCRATCH", raising=False)


# -- the expression environment ---------------------------------------------

GATED = """
cflow: 2
name: t
nodes:
  intake: {prompt: I, force_target: true}
  accept:
    prompt: "parent of ${session.driver} is ${session.parent}"
    ask:
      prompt: "accept?"
      from: [{role: parent}]
      otherwise: human
      options:
        accept: {outcome: ok, description: go}
        revise: {outcome: revise, description: again}
  work: {prompt: W}
body:
  seq:
    - intake
    - cond:
        - if: "$session.parent != null and $session.parent != ''"
          then: [accept]
        - else: []
    - work
"""


def _start(tmp_path, *, parent, driver="w1", src=GATED):
    chart = frontend.compile_text(textwrap.dedent(src))
    return runtime.start(chart, cwd=str(tmp_path), scope=driver, caps={}, now=T0,
                         driver=driver, driver_parent=parent)


def _kw(tmp_path, scope="w1"):
    return {"cwd": str(tmp_path), "scope": scope, "now": T0}


def _do(st, tmp_path, label, outcome="ok"):
    hit = [t["instance"] for t in st["tasks"] if t["label"] == label]
    assert hit, [t["label"] for t in st["tasks"]]
    return runtime.report(hit[0], outcome, None, **_kw(tmp_path))


def test_env_carries_the_session_pair():
    st = {"driver": "w1", runtime.DRIVER_PARENT: "boss"}
    r = SimpleNamespace(state=st)
    env_session = {"driver": runtime.driver_of(r.state), "parent": runtime.driver_parent_of(r.state)}
    assert env_session == {"driver": "w1", "parent": "boss"}
    assert "session" in runtime._VALUE_ROOTS
    assert runtime._is_value_ref("session.parent")


def test_a_run_with_a_parent_stands_the_parent_accept(tmp_path):
    st = _start(tmp_path, parent="boss")
    st = _do(st, tmp_path, "intake")
    # an ask's task stands in ``asks`` (routed to the parent), not in ``tasks``
    assert [a["label"] for a in st["asks"]] == ["accept"] and st["tasks"] == []
    # the prompt reads both names; a run without coding-plan has nothing missing
    assert st["asks"][0]["task_prompt"] == "parent of w1 is boss"


def test_a_run_without_a_parent_skips_it(tmp_path):
    st = _start(tmp_path, parent="")
    st = _do(st, tmp_path, "intake")
    assert [t["label"] for t in st["tasks"]] == ["work"] and not st.get("asks")


def test_an_unknown_root_reads_null_so_an_old_env_skips_the_gate():
    """An old daemon's env has no ``session``: the reference is null, and the
    `!= null` half keeps the gate down there (deploy order, plan n-deploy)."""
    from claude_launcher.cflow2 import expr
    assert expr.truthy(expr.evaluate("$session.parent != null and $session.parent != ''", {})) is False
    assert expr.truthy(expr.evaluate("$session.parent != null and $session.parent != ''",
                                     {"session": {"parent": ""}})) is False
    assert expr.truthy(expr.evaluate("$session.parent != null and $session.parent != ''",
                                     {"session": {"parent": "boss"}})) is True


# -- improv-worker-v2 ----------------------------------------------------------

def _worker_chart():
    from claude_launcher.cflow2 import layers
    from pathlib import Path
    src = Path(__file__).resolve().parents[1] / "src/claude_launcher/workflows/v2/improv-worker-v2.yaml"
    return src.read_text(encoding="utf-8")


def test_worker_definition_gates_the_parent_accept_on_a_parent():
    text = _worker_chart()
    assert "parent-plan-accept:" in text
    assert 'if: "$session.parent != null and $session.parent != \'\'"' in text
    i_accept = text.index("seq: [parent-plan-accept], bind: parent_accept")
    i_user = text.index("try: [{seq: [coding-approval], bind: coding_approval}]")
    assert i_accept < i_user, "the parent's accept comes before the user's gate"
    # the accept's prompt reads nothing only coding-plan writes
    block = text[text.index("  parent-plan-accept:"):text.index("  coding-approval:\n")]
    assert "${result['coding-plan']" not in block
    assert "from: [{role: parent}]" in block and "timeout: 1800" in block
    assert "otherwise: human" in block


# -- the parent's move request -------------------------------------------------

MOVER = """
cflow: 2
name: t
nodes:
  item: {prompt: I, force_target: true}
  work: {prompt: W}
  wrap: {prompt: X}
body:
  seq: [item, work, wrap]
"""


def _mover(tmp_path, parent="boss"):
    st = _start(tmp_path, parent=parent, src=MOVER)
    return _do(st, tmp_path, "item")


def test_the_parent_files_and_only_a_person_grants(tmp_path):
    st = _mover(tmp_path)
    out = runtime.request_child_move("item", "my plan dropped the API half", parent="boss",
                                     **_kw(tmp_path))
    req = out["move_request"]
    assert req["filed_by"] == runtime.FILED_BY_PARENT and req["by"] == "boss"
    # the child is held, and told it is the parent's request
    with pytest.raises(runtime.FlowError, match="your parent session boss asked"):
        _do(out, tmp_path, "work")
    # the child cannot withdraw it
    with pytest.raises(runtime.FlowError, match="cannot withdraw it"):
        runtime.cancel_move_request(by="w1", **_kw(tmp_path))
    # the child cannot replace it with its own
    with pytest.raises(runtime.FlowError, match="cannot replace it"):
        runtime.request_move("item", "mine", by="w1", **_kw(tmp_path))
    # the parent cannot grant its own request
    with pytest.raises(runtime.FlowError, match="only a person answers it"):
        runtime.resolve_move("approve", by="boss", caller=runtime.CALLER_PARENT, **_kw(tmp_path))
    # a person does
    out = runtime.resolve_move("approve", by="user", **_kw(tmp_path))
    assert out["move_request"]["decision"] == "approved"
    assert [t["label"] for t in out["tasks"]] == ["item"]


def test_the_parent_withdraws_its_own(tmp_path):
    _mover(tmp_path)
    runtime.request_child_move("item", "replan", parent="boss", **_kw(tmp_path))
    with pytest.raises(runtime.FlowError, match="only it withdraws it"):
        runtime.cancel_child_move(parent="other", **_kw(tmp_path))
    out = runtime.cancel_child_move(parent="boss", **_kw(tmp_path))
    assert runtime.pending_move(runtime.RunStore(str(tmp_path), "w1").load_state()) is None
    assert [t["label"] for t in out["tasks"]] == ["work"]
    with pytest.raises(runtime.FlowError, match="no move request of yours"):
        runtime.cancel_child_move(parent="boss", **_kw(tmp_path))


def test_only_the_parent_files_and_not_over_the_childs_own(tmp_path):
    _mover(tmp_path)
    with pytest.raises(runtime.FlowError, match="is not the parent"):
        runtime.request_child_move("item", "x", parent="stranger", **_kw(tmp_path))
    with pytest.raises(runtime.FlowError, match="'reason' is required"):
        runtime.request_child_move("item", " ", parent="boss", **_kw(tmp_path))
    runtime.request_move("item", "child's own", by="w1", **_kw(tmp_path))
    with pytest.raises(runtime.FlowError, match="already has its own move request"):
        runtime.request_child_move("item", "x", parent="boss", **_kw(tmp_path))


def test_a_run_without_a_parent_takes_no_parent_request(tmp_path):
    _mover(tmp_path, parent="")
    with pytest.raises(runtime.FlowError, match="is not the parent"):
        runtime.request_child_move("item", "x", parent="boss", **_kw(tmp_path))


# -- the parent-child thread: store -------------------------------------------

def test_store_opens_and_reuses_the_channel_but_does_not_reopen_it(tmp_path):
    """claunch-8aw16.16.1: the parent's call reuses the channel; a closed one
    stays closed. Its text is kept there and shows as new posts, and only the
    person's own message reopens it."""
    st = S.ThreadStore(tmp_path / "threads.sqlite3")
    res = st.open_for_parent("boss", "w1", "plan talk", "hello")
    t = res["thread"]
    assert res["created"] and "reopened" not in res
    assert t["session"] == "w1" and t["guests"][0]["session"] == "boss"
    assert t["guests"][0]["invited_by"] == "boss"          # the parent, not the user
    assert res["message"]["author"] == S.GUEST and res["message"]["guest"] == "boss"
    assert st.parent_channel("w1", "boss")["id"] == t["id"]

    st.set_status(S.USER, t["id"], "closed")
    again = st.open_for_parent("boss", "w1", "ignored title", "are you there?")
    assert again["thread"]["id"] == t["id"] and not again["created"]
    assert again["thread"]["status"] == "closed"            # not reopened by the parent
    assert again["message"]["body"] == "are you there?"     # kept in it
    assert again["thread"]["new_posts"] == 1
    read = st.read(t["id"], reader="boss")
    assert [m["body"] for m in read["messages"]][-1] == "are you there?"
    # the person's own message still reopens it
    back = st.post(S.USER, t["id"], "reopen please")
    assert back["reopened"] is True and back["thread"]["status"] == "open"

    assert st.parent_channel("w1", "nobody") is None
    with pytest.raises(S.ThreadError):
        st.open_for_parent("w1", "w1")


def test_store_opens_a_new_channel_once_the_parent_left(tmp_path):
    st = S.ThreadStore(tmp_path / "threads.sqlite3")
    first = st.open_for_parent("boss", "w1")["thread"]["id"]
    st.uninvite("boss", first, "boss")
    second = st.open_for_parent("boss", "w1")
    assert second["created"] and second["thread"]["id"] != first


# -- the parent-child thread: route -------------------------------------------

class _Def(SimpleNamespace):
    def to_dict(self):
        return {"name": self.name}


class _Sess:
    def __init__(self, name, parent=""):
        self.sdef = _Def(name=name, parent=parent, cwd="")
        self.exited = False
        self.held_at = None
        self.delivered = []
        self.draft = False
        self.typing = False

    def draft_open(self):
        return self.draft

    def keyboard_busy(self):
        return False

    def queue_delivery(self, text, on_done=None):
        text = text() if callable(text) else text
        self.delivered.append(text)
        if on_done:
            on_done(True)
        return True


class _Mgr:
    def __init__(self, sessions):
        self.sessions = {s.sdef.name: s for s in sessions}
        self.exit_hooks = []
        self.launch_hooks = []

    def get(self, name):
        if name not in self.sessions:
            raise KeyError(name)
        return self.sessions[name]

    def list(self):
        return list(self.sessions.values())

    def children(self, name):
        return [n for n, s in self.sessions.items() if s.sdef.parent == name]

    def wake_soon(self, name, **_kw):
        return False

    def ancestors(self, name):
        out, cur = [], self.sessions[name].sdef.parent
        while cur and cur in self.sessions:
            out.append(cur)
            cur = self.sessions[cur].sdef.parent
        return out

    def require_commands(self, actor, target):
        if actor != target and actor not in self.ancestors(target):
            raise RuntimeError(f"session {actor!r} does not command {target!r}")


def _run(tmp_path, scenario, sessions):
    mgr = _Mgr(sessions)
    app = web.Application()
    app["manager"] = mgr
    threads_api.install(app, S.ThreadStore(tmp_path / "threads.sqlite3"))

    async def go():
        async with TestClient(TestServer(app)) as client:
            async def req(method, path, body=None, status=200):
                resp = await client.request(method, path, json=body)
                data = await resp.json()
                assert resp.status == status, data
                return data
            await scenario(req, mgr, app)

    asyncio.run(go())


def test_route_lets_ancestors_in_and_tells_both(tmp_path):
    async def scenario(req, mgr, app):
        res = await req("POST", "/api/threads/parent-channel",
                        {"session": "boss", "child": "w1", "text": "@w1 why two stores?"})
        tid = res["thread"]["id"]
        assert res["created"] and res["thread"]["session"] == "w1"
        assert any("as its parent" in b for b in mgr.sessions["boss"].delivered)
        told = mgr.sessions["w1"].delivered[-1]
        assert "boss opened a parent-child thread" in told and "why two stores?" in told
        # a grandparent is an ancestor too
        await req("POST", "/api/threads/parent-channel", {"session": "top", "child": "w1"})
        # a sibling, the child itself, the user and an unknown child are refused
        await req("POST", "/api/threads/parent-channel", {"session": "w2", "child": "w1"}, status=403)
        await req("POST", "/api/threads/parent-channel", {"child": "w1"}, status=400)
        await req("POST", "/api/threads/parent-channel", {"session": "boss", "child": "ghost"}, status=404)
        # closed, and the same call writes into it without reopening it
        # (claunch-8aw16.16.1): the message is kept and shows as new posts
        await req("POST", f"/api/threads/{tid}/close", {})
        again = await req("POST", "/api/threads/parent-channel",
                          {"session": "boss", "child": "w1", "text": "still here"})
        assert again["thread"]["id"] == tid and not again["created"]
        assert again["thread"]["status"] == "closed" and again["thread"]["new_posts"] == 1
        assert "reopened" not in again
        told = mgr.sessions["w1"].delivered[-1]
        assert "boss wrote in your parent-child thread" in told
        assert "This thread is closed" in told and "still here" in told
    _run(tmp_path, scenario, [_Sess("top"), _Sess("boss", "top"), _Sess("w1", "boss"),
                              _Sess("w2", "boss")])


def test_spawn_eligibility():
    from claude_launcher.daemon import api
    plan = SimpleNamespace(workflow="improv-worker-v2", role="worker")
    sess = SimpleNamespace(sdef=SimpleNamespace(quick_fork_of=None))
    assert api._wants_parent_channel("boss", plan, sess, {})
    assert not api._wants_parent_channel("", plan, sess, {})
    assert not api._wants_parent_channel("boss", SimpleNamespace(workflow="-", role=""), sess, {})
    assert not api._wants_parent_channel("boss", SimpleNamespace(workflow="", role=""), sess, {})
    assert not api._wants_parent_channel(
        "boss", SimpleNamespace(workflow="improv-worker-v2", role="reviewer"), sess, {})
    assert not api._wants_parent_channel("boss", plan, sess, {"fork": True})
    assert not api._wants_parent_channel(
        "boss", plan, SimpleNamespace(sdef=SimpleNamespace(quick_fork_of="boss")), {})


# -- the parent is told about the child's plan ---------------------------------

OPTS = [{"label": "A", "effect": "fast", "risk": "untested", "recommended": True},
        {"label": "B", "effect": "safe", "risk": "slow"}]
PLAN = {"session": "w1", "by": "w1", "revision": 0, "title": "Ship X",
        "steps": [{"id": "d1", "kind": "decision", "title": "storage", "options": OPTS},
                  {"id": "s1", "kind": "step", "title": "do it"}]}


def _plan_run(tmp_path, scenario, parent="boss", parent_alive=True):
    from test_qa_api import FakeManager, FakeSession
    w1 = FakeSession("w1")
    w1.sdef = SimpleNamespace(name="w1", project="claunch", cwd="", parent=parent)
    boss = FakeSession("boss", held=not parent_alive)
    mgr = FakeManager([w1, boss])
    app = web.Application()
    app["manager"] = mgr
    plan_api.install(app, P.PlanStore(tmp_path / "plan.sqlite3"))

    async def go():
        async with TestClient(TestServer(app)) as client:
            async def req(method, path, body=None, status=200):
                resp = await client.request(method, path, json=body)
                data = await resp.json()
                assert resp.status == status, data
                return data
            await scenario(req, mgr)

    asyncio.run(go())


def test_the_parent_is_told_of_changes_and_picks(tmp_path):
    async def scenario(req, mgr):
        await req("POST", "/api/plan", PLAN)
        told = mgr.sessions["boss"].delivered
        assert told and told[-1].startswith(plan_api.PREFIX)
        assert "child w1 changed its plan (plan_set)" in told[-1] and "plan_get session=w1" in told[-1]
        await req("POST", "/api/plan/node/s1", {"session": "w1", "by": "w1", "status": "doing"})
        assert "changed its plan (node s1)" in told[-1]
        n = len(told)
        await req("POST", "/api/plan/node/d1/decide", {"session": "w1", "rev": 1, "choice": "B",
                                                        "note": "keep it safe"})
        assert len(told) == n + 1
        assert 'the user decided on child w1' in told[-1] and '"B"' in told[-1]
        assert "> keep it safe" in told[-1]
        # the child is not told of the parent's plan
        before = len(mgr.sessions["w1"].delivered)
        await req("POST", "/api/plan", {**PLAN, "session": "boss", "by": "boss"})
        assert len(mgr.sessions["w1"].delivered) == before
    _plan_run(tmp_path, scenario)


def test_no_parent_no_notice(tmp_path):
    async def scenario(req, mgr):
        await req("POST", "/api/plan", PLAN)
        assert mgr.sessions["boss"].delivered == []
    _plan_run(tmp_path, scenario, parent="")


def test_notice_is_held_back_while_the_parent_accept_stands(tmp_path, monkeypatch):
    from claude_launcher.daemon import cflow2_pause
    monkeypatch.setattr(cflow2_pause, "session_at_parent_accept", lambda mgr, name: True)

    async def scenario(req, mgr):
        await req("POST", "/api/plan", PLAN)
        assert mgr.sessions["boss"].delivered == []
        # the user's pick still reaches the parent
        await req("POST", "/api/plan/node/d1/decide", {"session": "w1", "rev": 1, "choice": "A"})
        assert "the user decided on child w1" in mgr.sessions["boss"].delivered[-1]
    _plan_run(tmp_path, scenario)


def test_parent_accept_node_is_read_from_the_run(tmp_path):
    from claude_launcher.daemon import cflow2_pause
    st = _start(tmp_path, parent="boss")
    _do(st, tmp_path, "intake")
    assert cflow2_pause.scope_at(str(tmp_path), "w1", ("accept",)) is True
    assert cflow2_pause.scope_at(str(tmp_path), "w1", cflow2_pause.PARENT_ACCEPT_NODES) is False


# -- d3: the user's gate stays the user's (claunch-pubfq) ----------------------

TWO_GATES = """
cflow: 2
name: t
nodes:
  intake: {prompt: I, force_target: true}
  accept:
    prompt: A
    ask:
      prompt: "accept?"
      from: [{role: parent}]
      otherwise: human
      options:
        accept: {outcome: ok, description: go}
        revise: {outcome: revise, description: again}
  user-gate:
    prompt: U
    ask:
      prompt: "code?"
      otherwise: human
      options:
        approve-once: {outcome: ok, description: once}
        reject: {outcome: rejected, description: no}
  work: {prompt: W}
body:
  seq: [intake, accept, user-gate, work]
"""


def test_the_parent_accepts_the_plan_but_not_the_users_gate(tmp_path):
    st = _start(tmp_path, parent="boss", src=TWO_GATES)
    st = _do(st, tmp_path, "intake")
    # (b) the parent's answer on the ask that names it is taken
    st = runtime.approve("accept", decision="accept", caller=runtime.CALLER_PARENT,
                         by="boss", **_kw(tmp_path))
    assert [a["label"] for a in st["asks"]] == ["user-gate"]
    # (a) the parent's answer on the user's gate is refused, nothing applied
    with pytest.raises(runtime.FlowError, match="does not name the parent"):
        runtime.approve("user-gate", decision="approve-once",
                        caller=runtime.CALLER_PARENT, by="boss", **_kw(tmp_path))
    st = runtime.status(**_kw(tmp_path), tick=False)
    assert [a["label"] for a in st["asks"]] == ["user-gate"]
    # the person answers it
    st = runtime.approve("user-gate", decision="approve-once", **_kw(tmp_path))
    assert [t["label"] for t in st["tasks"]] == ["work"]


def test_worker_coding_gates_do_not_name_the_parent():
    """The two coding-approval gates carry no ``from``: the engine refuses the
    parent there (``_parent_declared``), so the parent's accept never stands in
    for the user's (decision d3)."""
    text = _worker_chart()
    for name, end in (("  coding-approval:\n", "  coding-approval-routing:\n"),
                      ("  coding-approval-routing:\n", "  merge-approval:\n")):
        block = text[text.index(name):text.index(end)]
        assert "otherwise: human" in block, name
        assert "from:" not in block, name


def test_the_parent_channel_opens_muted_and_keeps_what_the_person_set(tmp_path):
    """claunch-1a6ol: the plan channel the machinery opens -- at spawn and
    through thread_open_child's route -- is muted. A reused one keeps what
    the person set (user decision D2) -- a closed one included, since the
    parent's call no longer reopens it (claunch-8aw16.16.1); a parent may open
    a new one unmuted on purpose."""
    async def scenario(req, mgr, app):
        spawned = await app["thread_parent_channel"]("boss", "w1", title="plan", at_spawn=True, muted=True)
        tid = spawned["thread"]["id"]
        assert spawned["created"] and spawned["thread"]["muted"] is True
        await req("POST", f"/api/threads/{tid}/unmute", {})
        again = await req("POST", "/api/threads/parent-channel", {"session": "boss", "child": "w1"})
        assert again["thread"]["id"] == tid and again["thread"]["muted"] is False
        await req("POST", f"/api/threads/{tid}/close", {})
        reused = await req("POST", "/api/threads/parent-channel", {"session": "boss", "child": "w1"})
        assert reused["thread"]["status"] == "closed" and reused["thread"]["muted"] is False
        # The route's own new channel is muted by default...
        fresh = await req("POST", "/api/threads/parent-channel", {"session": "boss", "child": "w2"})
        assert fresh["created"] and fresh["thread"]["muted"] is True
        # ...unless the parent says otherwise.
        loud = await req("POST", "/api/threads/parent-channel",
                         {"session": "top", "child": "w3", "muted": False})
        assert loud["created"] and loud["thread"]["muted"] is False
    _run(tmp_path, scenario, [_Sess("top"), _Sess("boss", "top"), _Sess("w1", "boss"),
                              _Sess("w2", "boss"), _Sess("w3", "top")])


def test_the_spawn_path_asks_for_a_muted_channel():
    """api.py's spawn hands the parent channel muted=True (claunch-1a6ol)."""
    import inspect
    from claude_launcher.daemon import api
    src = inspect.getsource(api)
    at = src.index("plan 협의\", at_spawn=True")
    assert "muted=True" in src[at:at + 300]
