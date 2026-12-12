"""The workspace gate's redesign (claunch-fnu6g E).

Three engine rules, each pinned on its own:

* ``ask option by: user`` -- a person's option. The engine refuses it to a
  routed responder, the parent, and the driver's ``otherwise: self``
  fallback, journals the refusal and keeps the question moving toward a
  person (never applies it).
* ``from: [{owner: true}]`` -- the recorded owner of the run's own worktree
  (D7). Asked directly; skipped at once, with no deadline spent, when there is
  no record, when the owner is the run's driver, or when the owner has exited.
* the ``branch-setup`` split (D10) -- every reader of
  ``result['branch-setup'].value.<field>`` still resolves, because the join
  node keeps the old label and returns.
"""

from __future__ import annotations

import json
import re
import subprocess
import textwrap
from pathlib import Path

import pytest

from claude_launcher.cflow import responders
from claude_launcher.cflow2 import asks, frontend, inputs, layers, runtime
from claude_launcher.daemon import tree_access

T0 = 1_000_000.0
SCOPE = "w1"
WORKFLOW = (Path(__file__).resolve().parents[1] / "src/claude_launcher/workflows/v2"
            / "improv-worker-v2.yaml")

PERSON_ONLY = """
nodes:
  a:
    prompt: a
    ask:
      prompt: "how should this land?"
      from: [{role: parent}]
      otherwise: human
      timeout: 60
      options:
        ship: {description: land it}
        take-over: {description: take the tree over, by: user}
  b: {prompt: b}
body:
  try: [a, b]
  catch: {declined: b}
"""

SELF_FALLBACK = """
nodes:
  a:
    prompt: a
    ask:
      prompt: "how should this land?"
      otherwise: self
      options:
        ship: {description: land it}
        take-over: {description: take the tree over, by: user}
  b: {prompt: b}
body:
  try: [a, b]
  catch: {declined: b}
"""

OWNER_ASK = """
nodes:
  a:
    prompt: a
    ask:
      prompt: "whose tree is this?"
      from: [{owner: true}]
      otherwise: human
      timeout: 300
      options:
        current: {description: go on here}
  b: {prompt: b}
body:
  try: [a, b]
  catch: {declined: b}
"""


def _compile(src, cwd=None):
    return frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(src))


class Drv:
    def __init__(self, tmp_path, *, src=PERSON_ONLY, parent="boss", driver="w1",
                 scope=SCOPE, cwd=None):
        self.cwd = str(cwd or tmp_path)
        self.scope = scope
        chart = _compile(src)
        runtime.start(chart, cwd=self.cwd, scope=self.scope, caps={}, now=T0,
                      driver=driver, driver_parent=parent, mesh="m")

    def kw(self, now=T0):
        return {"cwd": self.cwd, "scope": self.scope, "now": now}

    def status(self, now=T0):
        return runtime.status(cwd=self.cwd, scope=self.scope, now=now)

    def ask(self, now=T0):
        return self.status(now)["asks"][0]

    def events(self, kind):
        return [e for e in runtime.journal(cwd=self.cwd, scope=self.scope)
                if e.get("event") == kind]


class Nudges:
    def __init__(self):
        self.sent = []

    def __call__(self, session, message, cwd=None):
        self.sent.append((session, message))
        return [session]


def _empty_pool(**_):
    return responders.Pool(mesh="m", me="w1", members={}, reachable=set())


# -- the declarations ----------------------------------------------------------


def test_by_user_compiles_and_is_the_only_value():
    chart = _compile(PERSON_ONLY)
    ask = next(n for n in chart.nodes.values() if n.get("ask")).get("ask")
    opts = {o["name"]: o for o in ask["options"]}
    assert opts["take-over"]["by"] == "user"
    assert "by" not in opts["ship"]
    with pytest.raises(frontend.FrontendError, match="must be 'user'"):
        _compile(PERSON_ONLY.replace("by: user", "by: agent"))


def test_the_owner_group_compiles_and_takes_no_role():
    chart = _compile(OWNER_ASK)
    ask = next(n for n in chart.nodes.values() if n.get("ask")).get("ask")
    assert ask["from"] == [{"role": "owner", "scope": "any", "connect": False,
                            "owner": True}]
    with pytest.raises(frontend.FrontendError, match="no 'role'"):
        _compile(OWNER_ASK.replace("{owner: true}", "{owner: true, role: reviewer}"))
    with pytest.raises(frontend.FrontendError, match="true or false"):
        _compile(OWNER_ASK.replace("{owner: true}", "{owner: 'yes'}"))


# -- by: user is refused to every non-person answerer --------------------------


def _route(d, *, nudges=None, alive_fn=None, owner_alive_fn=None):
    nudges = nudges if nudges is not None else Nudges()
    sent = []
    asks.route(pool_fn=_empty_pool,
               deliver_fn=lambda rec, ctx: sent.append(rec), nudge_fn=nudges,
               alive_fn=alive_fn, owner_alive_fn=owner_alive_fn, **d.kw())
    return nudges, sent


def test_a_responder_cannot_take_a_person_only_option(tmp_path):
    d = Drv(tmp_path)
    _route(d)
    assert d.ask()["asked"] == ["boss"]
    receipt = runtime.answer(d.ask()["ask"], "take-over", "it should be mine",
                             by_session="boss", **d.kw())
    assert receipt.get("refused") == "take-over"
    assert "person's option" in receipt["note"]
    assert d.events("ask_person_only_refused")[-1]["decision"] == "take-over"
    # nothing applied: the question moved to the person (no group left)
    rec = d.ask()
    assert rec["resolution"] == "human"
    assert "answer" not in rec
    # a person may still take it
    runtime.approve("a", decision="take-over", caller=runtime.CALLER_USER, **d.kw())
    assert (d.status().get("asks") or []) == []


def test_the_parent_approver_cannot_take_a_person_only_option(tmp_path):
    d = Drv(tmp_path)
    _route(d)
    with pytest.raises(runtime.FlowError, match="person's option"):
        runtime.approve("a", decision="take-over", caller=runtime.CALLER_PARENT,
                        by="boss", **d.kw())
    assert d.events("ask_person_only_refused")[-1]["channel"] == "parent"
    # the question stays where it stands
    assert d.ask()["resolution"] == "asked"


def test_the_driver_on_a_self_fallback_cannot_take_a_person_only_option(tmp_path):
    d = Drv(tmp_path, src=SELF_FALLBACK)
    assert d.ask()["resolution"] == "self"
    with pytest.raises(runtime.FlowError, match="person's option"):
        runtime.approve("a", decision="take-over", caller=runtime.CALLER_AGENT, **d.kw())
    assert d.events("ask_person_only_refused")[-1]["channel"] == "self"


def test_the_status_payload_shows_by(tmp_path):
    d = Drv(tmp_path)
    opts = {o["name"]: o for o in d.ask()["options"]}
    assert opts["take-over"]["by"] == "user"
    assert "by" not in opts["ship"]


# -- owner routing (D7) --------------------------------------------------------


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "master")
    _git(main, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
         "--allow-empty", "-m", "init")
    wt = tmp_path / "wt"
    _git(main, "worktree", "add", "-q", "-b", "side", str(wt))
    return main, wt


def _own(repo, owner):
    main, wt = repo
    tree_access.record_owner(str(wt), owner, source="created")
    return wt


def test_the_recorded_owner_is_asked_directly(tmp_path, repo):
    wt = _own(repo, "boss")
    d = Drv(tmp_path, src=OWNER_ASK, cwd=wt)
    nudges, delivered = _route(d, alive_fn=lambda name: True)
    rec = d.ask()
    assert rec["asked"] == ["boss"] and rec["resolution"] == "asked"
    assert rec["deadline"] == pytest.approx(T0 + 300)
    assert [s for s, _ in nudges.sent] == ["boss"]
    assert delivered == []


def test_an_owner_that_is_the_driver_falls_to_the_person_at_once(tmp_path, repo):
    wt = _own(repo, "w1")            # the run's own driver owns the tree
    d = Drv(tmp_path, src=OWNER_ASK, cwd=wt, driver="w1")
    _route(d, alive_fn=lambda name: True)
    rec = d.ask()
    assert rec["resolution"] == "human" and rec["asked"] == []
    assert any("own driver" in str(s) for s in rec["skipped"])
    assert rec["deadline"] is None   # no 300 s spent


def test_an_exited_owner_falls_to_the_person_at_once(tmp_path, repo):
    wt = _own(repo, "boss")
    d = Drv(tmp_path, src=OWNER_ASK, cwd=wt)
    _route(d, alive_fn=lambda name: False)
    rec = d.ask()
    assert rec["resolution"] == "human" and rec["asked"] == []
    assert any("is not live" in str(s) for s in rec["skipped"])
    assert rec["deadline"] is None


def test_a_held_owner_is_skipped_by_the_stricter_reading(tmp_path, repo):
    """D7: the owner group uses a liveness reading where a *held* session is
    not live, even though a held session can still answer a question it was
    already part of (the parent group's ``alive_fn``)."""
    wt = _own(repo, "boss")
    d = Drv(tmp_path, src=OWNER_ASK, cwd=wt)
    _route(d, alive_fn=lambda name: True, owner_alive_fn=lambda name: False)
    rec = d.ask()
    assert rec["resolution"] == "human" and rec["asked"] == []
    assert any("is not live" in str(s) for s in rec["skipped"])


def test_a_held_owner_is_not_live_for_the_daemon_reading():
    from types import SimpleNamespace

    from claude_launcher.daemon.cflow2_clock import Cflow2Clock

    class Mgr:
        def __init__(self, sessions):
            self.sessions = sessions

        def get(self, name):
            return self.sessions[name]

    sessions = {"run": SimpleNamespace(exited=False, held_at=None),
                "held": SimpleNamespace(exited=True, held_at="t"),
                "gone": SimpleNamespace(exited=True, held_at=None)}
    clock = Cflow2Clock(Mgr(sessions), threaded=False)
    assert clock._ask_owner_alive("run") is True
    assert clock._ask_owner_alive("held") is False
    assert clock._ask_owner_alive("gone") is False


def test_no_record_falls_to_the_person(tmp_path):
    d = Drv(tmp_path, src=OWNER_ASK)   # not a linked worktree: no record
    _route(d, alive_fn=lambda name: True)
    rec = d.ask()
    assert rec["resolution"] == "human" and rec["asked"] == []
    assert any("no recorded owner" in str(s) for s in rec["skipped"])


def test_who_answers_reports_the_recorded_owner(tmp_path, repo):
    wt = _own(repo, "boss")
    d = Drv(tmp_path, src=OWNER_ASK, cwd=wt)
    seen = asks.who_answers("a", cwd=d.cwd, scope=SCOPE, pool_fn=_empty_pool)
    assert seen["groups"][0]["asks"] == ["boss"]


# -- the branch-setup split (D10) ---------------------------------------------


def _doc():
    import yaml
    return yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=frontend._Loader)


def test_every_branch_setup_reader_is_a_field_of_the_join_returns():
    raw = WORKFLOW.read_text(encoding="utf-8")
    fields = set(re.findall(r"result\['branch-setup'\]\.value\.([A-Za-z_][A-Za-z0-9_]*)",
                            raw))
    assert fields, "the workflow must read result['branch-setup'] somewhere"
    returns = _doc()["nodes"]["branch-setup"]["returns"]["ok"]
    assert fields <= set(returns), (
        f"result['branch-setup'] readers ask for {sorted(fields - set(returns))}, "
        f"which the join node does not return")


def test_the_split_chain_resolves_the_join_value(tmp_path):
    """branch-plan -> a path node -> branch-setup(join) -> a reader. The reader
    renders the value the join reported, so a missing label or return fails
    here rather than as a KeyError in a live round."""
    from claude_launcher.cflow2 import check

    doc = _doc()
    doc["nodes"]["after"] = {"prompt": "branch=${result['branch-setup'].value.branch}"}
    doc["body"] = ["branch-plan",
                   {"seq": ["branch-in-place"], "bind": "branch_setup_path"},
                   "branch-setup", "after"]
    doc.pop("spec", None)
    chart = inputs.apply(
        frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                              resolve_include=layers.resolver()), {})
    assert [str(f) for f in check.check(chart) if f.level == "error"] == []
    kw = {"cwd": str(tmp_path), "scope": "p", "now": T0}
    st = runtime.start(chart, caps={}, **kw)
    plan = {"path": "branch-in-place", "mode": "new", "branch": "w1-x",
            "base": "master", "base_hash": "a" * 40,
            "worktree": str(tmp_path), "shared": False}
    [task] = st["tasks"]
    assert task["label"].endswith("branch-plan")
    st = runtime.report(task["instance"], "ok", plan, **kw)
    [task] = st["tasks"]
    assert task["label"].endswith("branch-in-place")
    value = {k: plan[k] for k in ("branch", "base", "base_hash", "worktree",
                                  "shared", "mode")}
    st = runtime.report(task["instance"], "ok", value, **kw)
    [task] = st["tasks"]
    assert task["label"].endswith("branch-setup")
    st = runtime.report(task["instance"], "ok", value, **kw)
    [task] = st["tasks"]
    assert task["label"].endswith("after")
    assert "branch=w1-x" in task["prompt"]
    from claude_launcher.cflow2 import store
    persisted = store.RunStore(kw["cwd"], kw["scope"]).load_state()
    assert persisted["result"]["branch-setup"] == {"outcome": "ok", "value": value}


# -- the move the activate verify asks for (E) ---------------------------------


def test_a_verify_result_follows_the_run_when_the_session_moves(tmp_path):
    """``workspace activate``'s verify asks the daemon to move the session into
    the approved tree (E), and the daemon moves the run slots with it. The
    verify job started in the old checkout must apply its outcome where the
    run now lives -- otherwise the moved run stays ``verifying`` forever, with
    a token no live job holds."""
    from claude_launcher.cflow2 import relocate, store as cflow2_store
    from claude_launcher.daemon import paths, work_location

    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    scope = "mover"
    chart = _compile("""
        nodes:
          a:
            prompt: a
            verify: ["true"]
            returns:
              ok: {x: int}
        body: [a]
    """)
    kw = {"cwd": str(old), "scope": scope, "now": T0}
    runtime.start(chart, caps={}, driver=scope, **kw)
    [task] = runtime.status(**kw)["tasks"]

    def mover(command, cwd, env, timeout):
        # The daemon's move happens while the verify subprocess is in flight:
        # the session's work location is written first, then its run slots
        # are moved (SessionManager.migrate).
        assert cwd == str(old)
        paths.session_dir(scope).mkdir(parents=True, exist_ok=True)
        work_location.write(scope, {
            "worktree": str(new), "repository": str(new), "branch": f"{scope}-x",
            "base": "master", "base_hash": "a" * 40, "run_cwd": str(old),
            "board_cwd": str(new), "board_db": ""})
        assert relocate.move_slots(str(old), str(new), scope)
        return (0, "ok", False)

    runtime.report(task["instance"], "ok", {"x": 1}, verify_runner=mover, **kw)
    runtime.verify_join(10)
    assert not cflow2_store.RunStore(str(old), scope).exists()
    moved = cflow2_store.RunStore(str(new), scope).load_state()
    assert moved["status"] == "done"
    assert moved["result"]["a"] == {"outcome": "ok", "value": {"x": 1}}


@pytest.mark.parametrize("tick", [True, False])
def test_status_reads_a_run_that_moves_away_mid_read_as_gone(tmp_path, monkeypatch, tick):
    """The move above runs on the verify thread while ``report`` reads the
    run back: if the slots leave between ``status``'s existence check and its
    load, the read answers "no run here" instead of raising (claunch-9sd22 --
    under -n 4 the test above failed with ``StoreError`` from that gap)."""
    from claude_launcher.cflow2 import relocate, store as cflow2_store

    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    scope = "mover"
    chart = _compile("""
        nodes:
          a: {prompt: a}
        body: [a]
    """)
    kw = {"cwd": str(old), "scope": scope, "now": T0}
    runtime.start(chart, caps={}, driver=scope, **kw)

    real = cflow2_store.RunStore.exists
    moves = []

    def exists_then_move(self):
        out = real(self)
        if out and not moves:
            moves.append(relocate.move_slots(str(old), str(new), scope))
        return out

    monkeypatch.setattr(cflow2_store.RunStore, "exists", exists_then_move)
    got = runtime.status(tick=tick, **kw)
    assert moves == [["mover@main"]]        # the slots did move mid-read
    assert got["status"] == "idle"
    assert runtime.status(cwd=str(new), scope=scope, now=T0)["status"] == "running"


# -- the tree effect a gate answer stands for (E) ------------------------------

GATE_ASK = """
nodes:
  workspace-gate:
    prompt: gate
    ask:
      prompt: "what now?"
      otherwise: human
      options:
        current: {outcome: current}
        override: {outcome: co-write}
        take-over: {outcome: taken-over, by: user}
  b: {prompt: next}
body:
  try: [workspace-gate, b]
  catch:
    current: b
    co-write: b
    taken-over: b
"""


def _gate_run(repo, scope="w1", driver="w1"):
    from claude_launcher.daemon import tree_access as ta

    main, wt = repo
    ta.record_owner(str(wt), "boss", source="created")
    chart = _compile(GATE_ASK)
    kw = {"cwd": str(wt), "scope": scope, "now": T0}
    runtime.start(chart, caps={}, driver=driver, **kw)
    return wt, kw


def test_a_persons_take_over_moves_the_tree_record(repo):
    """D3: the record survives its owner's exit, and a person's ``take over``
    (``by: user``) is what recovers it -- the engine applies the transfer when
    the answer is recorded."""
    wt, kw = _gate_run(repo)
    runtime.approve("workspace-gate", decision="take-over",
                    caller=runtime.CALLER_USER, **kw)
    rec = tree_access.tree_of(str(wt))
    assert rec["owner"] == "w1" and rec["taken_over_from"] == "boss"
    effects = [e for e in runtime.journal(cwd=kw["cwd"], scope=kw["scope"])
               if e.get("event") == "workspace_tree_effect"]
    assert effects[-1]["decision"] == "take-over" and effects[-1]["by"] == "user"


def test_a_persons_override_records_the_driver_as_co_writer(repo):
    wt, kw = _gate_run(repo)
    runtime.approve("workspace-gate", decision="override",
                    caller=runtime.CALLER_USER, **kw)
    rec = tree_access.tree_of(str(wt))
    assert rec["owner"] == "boss"          # ownership unchanged by override
    assert any(w.get("session") == "w1" for w in rec.get("co_writers") or [])
    effects = [e for e in runtime.journal(cwd=kw["cwd"], scope=kw["scope"])
               if e.get("event") == "workspace_tree_effect"]
    assert effects[-1]["decision"] == "override"


def test_a_failed_tree_record_write_keeps_the_answer(repo, monkeypatch):
    """claunch-0dxem: the record write is bookkeeping. When it raises, the
    person's answer stands and the run goes on -- the except branch logs and
    returns (it used to call a ``log`` the module never defined)."""
    wt, kw = _gate_run(repo)

    def boom(*_a, **_k):
        raise OSError("trees.json is not writable")

    monkeypatch.setattr(tree_access, "take_over", boom)
    runtime.approve("workspace-gate", decision="take-over",
                    caller=runtime.CALLER_USER, **kw)
    assert tree_access.tree_of(str(wt))["owner"] == "boss"
    events = runtime.journal(cwd=kw["cwd"], scope=kw["scope"])
    assert not [e for e in events if e.get("event") == "workspace_tree_effect"]
    assert any(e.get("event") == "approved" or e.get("decision") == "take-over"
               for e in events)


def _route_step(obj):
    """The packaged workflow's ``branch-setup-route`` step, found anywhere."""
    if isinstance(obj, dict):
        if obj.get("id") == "branch-setup-route":
            return obj
        for value in obj.values():
            found = _route_step(value)
            if found:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _route_step(value)
            if found:
                return found
    return None


def test_the_route_cond_reads_the_path_values_branch_plan_documents():
    """The route's ``if`` values and the values ``branch-plan`` tells a round to
    report must be the same set. They drifted once: the plan wrote
    ``branch-reuse`` while the route compared ``reuse``, so a reuse round fell
    into the ``else`` and ``branch-in-place`` ran ``git switch -c`` on a branch
    that already existed (review CHANGES REQUESTED @ b9f24603e)."""
    doc = _doc()
    plan = doc["nodes"]["branch-plan"]
    documented = set(re.findall(r"`(worktree-create|branch-in-place|branch-reuse)`",
                                plan["prompt"]))
    done_when = set(re.findall(r"(worktree-create|branch-in-place|branch-reuse)",
                               plan["done_when"]))
    route = _route_step(doc["procedures"]["worker-round"])
    routed = set(re.findall(r"value\.path == '([a-z-]+)'", json.dumps(route["cond"])))
    assert documented == done_when == {"worktree-create", "branch-in-place",
                                       "branch-reuse"}
    # branch-in-place is the else; every other documented path needs its own if.
    assert routed == documented - {"branch-in-place"}, (
        f"branch-plan documents {sorted(documented)} but the route compares "
        f"{sorted(routed)}; a mismatch sends that round into the else")
    else_branches = [c for c in route["cond"] if "else" in c]
    assert else_branches and "branch-in-place" in json.dumps(else_branches[0])


def test_each_documented_path_routes_to_its_own_node(tmp_path):
    """Drive the packaged cond itself: each path value reaches its own node."""
    cond = _route_step(_doc()["procedures"]["worker-round"])["cond"]
    doc = {
        "cflow": 2,
        "name": "route-probe",
        "nodes": {
            "branch-plan": {"prompt": "plan", "returns": {"ok": {"path": "str"}}},
            "worktree-create": {"prompt": "wt"},
            "branch-in-place": {"prompt": "bp"},
            "branch-reuse": {"prompt": "br"},
            "branch-setup": {"prompt": "join ${data.branch_setup_path}",
                             "returns": {"ok": {"branch": "str"}}},
            "after": {"prompt": "after"},
        },
        "body": ["branch-plan", {"id": "branch-setup-route", "cond": cond},
                 "branch-setup", "after"],
    }
    chart = inputs.apply(
        frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                              resolve_include=layers.resolver()), {})
    for path, node in (("worktree-create", "worktree-create"),
                       ("branch-in-place", "branch-in-place"),
                       ("branch-reuse", "branch-reuse")):
        kw = {"cwd": str(tmp_path / path), "scope": "p", "now": T0}
        (tmp_path / path).mkdir()
        st = runtime.start(chart, caps={}, **kw)
        [task] = st["tasks"]
        assert task["label"].endswith("branch-plan")
        st = runtime.report(task["instance"], "ok", {"path": path}, **kw)
        [task] = st["tasks"]
        assert task["label"].endswith(node), (
            f"path {path!r} routed to {task['label']!r}, not {node!r}")
