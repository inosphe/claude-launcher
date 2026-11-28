"""initial_reviewer: the plan review request before the gates (claunch-72cmk)
and the session header's review button (claunch-72cmk.1).

Three layers:

* the command ``claunch cflow2 pre-review`` (``claude_launcher.pre_review``)
  against a fake daemon client -- thread reuse, invite, mention, the
  per-revision marker, and the exit-code contract a wait probe reads;
* the definitions: improv-worker-v2 puts the request in front of plan-wait
  and in front of the approval gate only when the input is on, the shared
  procedure ``review-request`` is what both those places and the button's
  side run (review-request-v2) call, and the reviewer-ensure steps are one
  fragment;
* the daemon route the button presses, which refuses (with the reason) when
  no run is running.
"""

from __future__ import annotations

import json
import sqlite3
import textwrap

import pytest

from claude_launcher import daemon_client, pre_review
from claude_launcher.cflow2 import frontend, layers, runtime


# -- a fake daemon ---------------------------------------------------------------


class FakeClient:
    def __init__(self, threads=None, refuse_invite=None):
        self.threads = {t["id"]: dict(t, messages=list(t.get("messages") or []))
                        for t in (threads or [])}
        self.refuse_invite = refuse_invite
        self.calls = []
        self.n = 0

    def _public(self, t):
        return {k: v for k, v in t.items() if k != "messages"}

    def get(self, path, **_kw):
        self.calls.append(("GET", path))
        if path.startswith("/api/threads?"):
            return {"threads": [self._public(t) for t in self.threads.values()
                                if t.get("status") == "open"]}
        tid = path.split("/api/threads/", 1)[1].split("?", 1)[0]
        t = self.threads[tid]
        return {"thread": self._public(t), "messages": t["messages"]}

    def post(self, path, body=None, **_kw):
        self.calls.append(("POST", path, body))
        if path == "/api/threads":
            self.n += 1
            tid = f"th-new{self.n}"
            self.threads[tid] = {"id": tid, "session": body["session"], "title": body["title"],
                                 "status": "open", "guests": [],
                                 "messages": [{"body": body.get("text", "")}]}
            return {"thread": self._public(self.threads[tid])}
        tid = path.split("/api/threads/", 1)[1].split("/", 1)[0]
        t = self.threads[tid]
        if path.endswith("/guests"):
            if self.refuse_invite:
                raise daemon_client.DaemonClientError(self.refuse_invite, status=404)
            t["guests"].append({"session": body["guest"]})
            return {"thread": self._public(t)}
        if path.endswith("/messages"):
            t["messages"].append({"body": body["text"]})
            return {"thread": self._public(t), "message": {"body": body["text"]}}
        raise AssertionError(path)

    def posts(self, suffix):
        return [c for c in self.calls if c[0] == "POST" and c[1].endswith(suffix)]


def _plan_db(tmp_path, session="w1", revision=4, doc=None):
    path = tmp_path / "plan.sqlite3"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE plans (session TEXT PRIMARY KEY, revision INTEGER, doc TEXT, "
               "summary TEXT, created_at TEXT, updated_at TEXT)")
    doc = doc if doc is not None else {
        "title": "계획 제목", "goal": "목표 한 줄",
        "steps": [{"id": "s1", "kind": "step", "title": "단계 하나", "detail": "자세히"},
                  {"id": "d1", "kind": "decision", "title": "갈래",
                   "result": {"choice": "안 A"}}],
    }
    db.execute("INSERT INTO plans VALUES (?, ?, ?, '{}', '', '')",
               (session, revision, json.dumps(doc)))
    db.commit()
    db.close()
    return str(path)


def _run(client, tmp_path, *, phase="plan", reviewer="rv1", revision=4, plan_path=None):
    return pre_review.run(session="w1", reviewer=reviewer, issue="claunch-x", phase=phase,
                          client=client,
                          plan_path=plan_path or _plan_db(tmp_path, revision=revision))


# -- the command -----------------------------------------------------------------


def test_it_opens_the_thread_invites_and_mentions_the_reviewer(tmp_path):
    c = FakeClient()
    out = _run(c, tmp_path)
    assert out.status == "posted", out.line()
    (tid,) = c.threads
    t = c.threads[tid]
    assert t["title"] == "사전 리뷰 — claunch-x" and t["session"] == "w1"
    assert [g["session"] for g in t["guests"]] == ["rv1"]
    body = t["messages"][-1]["body"]
    assert body.startswith("@rv1 ")
    assert "요청 표식: pre-review rev 4" in body
    assert "계획 제목" in body and "단계 하나" in body and "안 A" in body
    # the reviewer answers the owner by name
    assert "`@w1`" in body


def test_it_is_apart_from_the_post_review_thread(tmp_path):
    c = FakeClient([{"id": "th-post", "session": "w1", "title": "리뷰 보고 — claunch-x",
                     "status": "open", "guests": []}])
    _run(c, tmp_path)
    assert set(c.threads) == {"th-post", "th-new1"}
    assert c.threads["th-post"]["messages"] == []


def test_the_same_revision_is_not_sent_twice(tmp_path):
    c = FakeClient()
    path = _plan_db(tmp_path)
    assert _run(c, tmp_path, plan_path=path).status == "posted"
    again = _run(c, tmp_path, phase="approval", plan_path=path)
    assert again.status == "skipped" and "rev 4" in again.why
    assert len(c.posts("/messages")) == 1
    # an invite is not repeated either
    assert len(c.posts("/guests")) == 1


def test_a_changed_plan_is_sent_again_in_the_same_thread(tmp_path):
    c = FakeClient()
    (tmp_path / "r4").mkdir()
    (tmp_path / "r5").mkdir()
    assert _run(c, tmp_path / "r4", revision=4).status == "posted"
    out = _run(c, tmp_path / "r5", phase="approval", revision=5)
    assert out.status == "posted"
    assert len(c.threads) == 1
    assert len(c.posts("/messages")) == 2


def test_manual_always_posts(tmp_path):
    c = FakeClient()
    path = _plan_db(tmp_path)
    _run(c, tmp_path, plan_path=path)
    out = _run(c, tmp_path, phase="manual", plan_path=path)
    assert out.status == "posted"
    assert len(c.posts("/messages")) == 2


def test_a_closed_thread_is_not_reused(tmp_path):
    c = FakeClient([{"id": "th-old", "session": "w1", "title": "사전 리뷰 — claunch-x",
                     "status": "closed", "guests": [{"session": "rv1"}]}])
    out = _run(c, tmp_path)
    assert out.status == "posted" and out.extra["thread"] == "th-new1"


def test_an_open_thread_of_another_owner_is_not_reused(tmp_path):
    c = FakeClient([{"id": "th-other", "session": "w9", "title": "사전 리뷰 — claunch-x",
                     "status": "open", "guests": []}])
    out = _run(c, tmp_path)
    assert out.extra["thread"] == "th-new1"


def test_an_existing_guest_is_not_invited_again(tmp_path):
    c = FakeClient([{"id": "th-pre", "session": "w1", "title": "사전 리뷰 — claunch-x",
                     "status": "open", "guests": [{"session": "rv1"}]}])
    out = _run(c, tmp_path)
    assert out.status == "posted" and out.extra["thread"] == "th-pre"
    assert c.posts("/guests") == []


@pytest.mark.parametrize("reviewer,why", [("", "no reviewer"), ("w1", "is this session")])
def test_no_reviewer_is_a_skip_and_touches_nothing(tmp_path, reviewer, why):
    c = FakeClient()
    out = _run(c, tmp_path, reviewer=reviewer)
    assert out.status == "skipped" and why in out.why
    assert c.calls == []


def test_a_refused_invite_is_a_reason_and_posts_nothing(tmp_path):
    c = FakeClient(refuse_invite="no session 'rv1' on this daemon")
    out = _run(c, tmp_path)
    assert out.status == "failed" and "no session 'rv1'" in out.why
    assert c.posts("/messages") == []


def test_a_missing_plan_still_asks(tmp_path):
    c = FakeClient()
    out = pre_review.run(session="w1", reviewer="rv1", issue="claunch-x", phase="plan",
                         client=c, plan_path=str(tmp_path / "none.sqlite3"))
    assert out.status == "posted" and "plan unread" in out.why


def test_the_exit_code_is_zero_for_every_handled_outcome(monkeypatch, capsys):
    """A wait probe re-polls on 1 -- the command never answers it -- and
    reads 2 as 'cannot tell'; the workflow goes on after one."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.delenv("CFLOW_DATA_PRE_REVIEW", raising=False)
    assert pre_review.main(["--phase", "plan"]) == 0
    assert capsys.readouterr().out.startswith("skipped: no session")
    monkeypatch.setenv("CLAUNCH_SESSION", "w1")
    assert pre_review.main(["--phase", "plan"]) == 0
    assert "no reviewer" in capsys.readouterr().out

    def boom(**_kw):
        raise RuntimeError("bad")

    monkeypatch.setattr(pre_review, "run", boom)
    assert pre_review.main(["--phase", "plan"]) == 2


def test_the_run_values_come_from_the_probe_environment(monkeypatch):
    monkeypatch.setenv("CFLOW_DATA_PRE_REVIEW", json.dumps({"code": 0, "reviewer": "rv1"}))
    monkeypatch.setenv("CFLOW_DATA_CLAIM", json.dumps({"issue": "claunch-y", "how": "claimed"}))
    monkeypatch.setenv("CFLOW_IN_ISSUE", "claunch-z")
    assert pre_review.reviewer_from_env() == "rv1"
    assert pre_review.issue_from_env() == "claunch-y"
    monkeypatch.setenv("CFLOW_DATA_CLAIM", json.dumps({"issue": None}))
    assert pre_review.issue_from_env() == "claunch-z"


def test_the_cli_registers_the_command():
    import argparse

    from claude_launcher import cli_cflow2

    p = argparse.ArgumentParser()
    cli_cflow2.register(p.add_subparsers(dest="cmd"))
    args = p.parse_args(["cflow2", "pre-review", "--phase", "manual"])
    assert args.phase == "manual" and callable(args.func)


# -- the definitions -------------------------------------------------------------


def _worker():
    return layers.load("improv-worker-v2")


def _ids(chart):
    return set(chart.nodes)


def _find(chart, pred):
    return [n for n in chart.nodes.values() if pred(n)]


def test_the_input_is_a_bool_off_by_default():
    meta = _worker().meta
    spec = (meta.get("inputs") or {})["initial_reviewer"]
    assert spec["type"] == "bool" and spec["default"] is False
    assert spec.get("set_by") == ["user"]


def test_the_requests_stand_before_plan_wait_and_the_approval_gate():
    """Read the item body as written: request 1 right before plan-wait,
    request 2 right before the approval cond, both behind the input; the
    reviewer is ensured once before the plan loop."""
    import yaml

    v2 = yaml.safe_load(open(layers.find("improv-worker-v2"), encoding="utf-8"))
    body = v2["procedures"]["item"]["body"]
    ensure = body[0]
    assert ensure["cond"][0]["if"] == "$data.inputs.initial_reviewer == true"
    # claunch-7yo1g: a found sibling's or ancestor's reviewer is asked about next
    assert ensure["cond"][0]["then"] == [{"seq": ["reviewer-ensure"], "bind": "pre_review"},
                                         {"call": "reviewer-reuse", "with": {"pre": True}}]
    loop = body[1]
    assert loop["id"] == "plan-work"
    plan = loop["loop"]["do"][0]["cond"][1]["else"]
    ids = [s.get("id") if isinstance(s, dict) else s for s in plan]
    i = ids.index("plan-wait")
    req1 = plan[i - 1]["cond"][0]
    assert req1["if"] == "$data.inputs.initial_reviewer == true"
    assert req1["then"] == {"call": "review-request", "with": {"phase": "plan", "ensure": False}}
    gates = next(j for j, s in enumerate(plan) if isinstance(s, dict) and "cond" in s
                 and any(isinstance(b.get("then"), dict) and b["then"].get("id") == "plain-approval"
                         for b in s["cond"]))
    req2 = plan[gates - 1]["cond"][0]
    assert req2["if"].startswith("$data.inputs.initial_reviewer == true and "
                                 "$data.inputs.require_coding_approval == true")
    assert req2["then"]["with"]["phase"] == "approval"


def test_the_request_never_holds_the_round():
    import yaml

    lib = yaml.safe_load(open(layers.find("review-request-common"), encoding="utf-8"))
    proc = lib["procedures"]["review-request"]
    post = proc["body"][1]
    assert post["wait"]["probe"] == ["claunch", "cflow2", "pre-review", "--phase", "$CFLOW_IN_PHASE"]
    assert post["wait"]["undecided_max"] == 1
    # YAML 1.1 reads a bare `on:` key as the boolean true
    assert post.get("on", post.get(True)) == {"undecidable": []}
    assert post["bind"] == "pre_review_req"
    assert proc["body"][0]["cond"][0]["then"] == {"seq": ["review-request-ensure"],
                                                  "bind": "pre_review"}


def test_reviewer_ensure_is_one_fragment_for_both_nodes():
    import yaml

    w = yaml.safe_load(open(layers.find("improv-worker-v2"), encoding="utf-8"))
    lib = yaml.safe_load(open(layers.find("review-request-common"), encoding="utf-8"))
    assert w["nodes"]["reviewer-ensure"]["prompt"].strip() == "${frag:reviewer-ensure-steps}"
    node = lib["procedures"]["review-request"]["nodes"]["review-request-ensure"]
    assert "${frag:reviewer-ensure-steps}" in node["prompt"]
    assert node["returns"] == w["nodes"]["reviewer-ensure"]["returns"]
    assert lib["fragments"]["reviewer-ensure-steps"].strip()


def test_the_compiled_worker_carries_the_steps_in_both_places():
    import yaml

    lib = yaml.safe_load(open(layers.find("review-request-common"), encoding="utf-8"))
    steps = lib["fragments"]["reviewer-ensure-steps"].strip()
    chart = _worker()
    ensure = [n for n in chart.nodes.values()
              if n.type == "task" and "reviewer-ensure" in n.id.rsplit("/", 1)[-1]]
    assert ensure, "no reviewer-ensure task compiled"
    for n in ensure:
        assert steps in (n.props.get("prompt") or ""), n.id


def test_the_button_side_run_is_declared_and_calls_the_procedure():
    chart = _worker()
    assert (chart.meta.get("sides") or {})["review"] == "review-request-v2"
    side = layers.load("review-request-v2")
    tasks = [n.id for n in side.nodes.values() if n.type == "task"]
    assert any(t.endswith("review-request-ensure") for t in tasks)
    waits = [n for n in side.nodes.values() if n.type == "wait"]
    assert [w.props["probe"][-1] for w in waits] == ["$CFLOW_IN_PHASE"]


def test_the_consume_rule_reaches_work_and_implement_only_when_on():
    chart = _worker()
    rule = chart.rules["pre-review-consume"]
    assert rule["when"] == "$data.inputs.initial_reviewer == true"
    work = layers.load("improv-work-v2")
    impl = next(n for n in work.nodes.values() if n.id.rsplit("/", 1)[-1] == "implement")
    assert any((r if isinstance(r, str) else r.get("id")) == "pre-review-consume"
               for r in impl.props.get("rules") or [])


# -- the side run, started beside a live main run --------------------------------


MAIN = """
cflow: 2
name: m
sides: {review: review-request-v2}
inputs:
  issue: {type: string, default: ""}
data:
  claim: {issue: null}
nodes:
  t: {prompt: T}
body:
  - t
"""


@pytest.fixture
def proj(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    d = tmp_path / "proj"
    d.mkdir()
    return d


def _start_main(proj):
    chart = frontend.compile_text(textwrap.dedent(MAIN))
    return runtime.start(chart, cwd=str(proj), scope="w1", caps={}, driver="w1",
                         inputs={"issue": "claunch-x"})


def _http(fn):
    import asyncio
    import time

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import api as api_mod
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=True)
        app = api_mod.build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            return await fn(client, {"Authorization": "Bearer sekrit"})
        finally:
            await client.close()

    return asyncio.run(run())


def test_the_button_route_refuses_without_a_running_run(proj):
    async def go(client, bearer):
        resp = await client.post("/api/cflow2/review-request", headers=bearer,
                                 json={"cwd": str(proj), "scope": "w1"})
        assert resp.status == 400
        assert "not running" in (await resp.json())["error"] or \
            "needs this session's" in (await resp.json())["error"]

    _http(go)


def test_the_button_route_starts_the_side_once(proj):
    _start_main(proj)

    async def go(client, bearer):
        resp = await client.post("/api/cflow2/review-request", headers=bearer,
                                 json={"cwd": str(proj), "scope": "w1"})
        assert resp.status == 200, await resp.text()
        out = await resp.json()
        assert out["side"]["scope"].endswith("+review")
        # a second press while it runs is refused with the reason
        again = await client.post("/api/cflow2/review-request", headers=bearer,
                                  json={"cwd": str(proj), "scope": "w1"})
        assert again.status == 400
        assert (await again.json())["error"]

    _http(go)
    st = runtime.status(cwd=str(proj), scope="w1+review", tick=False)
    assert st["inputs"]["issue"] == "claunch-x"
    assert [t["label"].rsplit("/", 1)[-1] for t in st["tasks"]] == ["review-request-ensure"]
    # the ensure's reviewer and the call's phase reach the posting probe
    # (`with` values without `$` are literals: "'manual'" or "true" as
    # strings sent the run past ensure and the CLI an invalid --phase)
    runtime.report(st["tasks"][0]["instance"], "ok",
                   {"code": 0, "reviewer": "s1-rev", "profile": None},
                   cwd=str(proj), scope="w1+review")
    seen = []

    def runner(cmd, cwd, env=None):
        seen.append((cmd, dict(env or {})))
        return (0, "posted\n")

    import time
    runtime.wait_tick(now=time.time() + 60, probe_runner=runner,
                      cwd=str(proj), scope="w1+review")
    runtime.wait_tick(now=time.time() + 120, probe_runner=runner,
                      cwd=str(proj), scope="w1+review")
    assert seen, "the posting probe never ran"
    cmd, env = seen[0]
    assert cmd[:4] == ["claunch", "cflow2", "pre-review", "--phase"]
    assert env.get("CFLOW_IN_PHASE") == "manual"
    assert json.loads(env["CFLOW_DATA_PRE_REVIEW"])["reviewer"] == "s1-rev"
    st = runtime.status(cwd=str(proj), scope="w1+review", tick=False)
    assert st["status"] == "done", st["status"]


def test_the_button_route_refuses_a_finished_run(proj):
    _start_main(proj)
    st = runtime.status(cwd=str(proj), scope="w1", tick=False)
    runtime.report(st["tasks"][0]["instance"], "ok", None, cwd=str(proj), scope="w1")

    async def go(client, bearer):
        resp = await client.post("/api/cflow2/review-request", headers=bearer,
                                 json={"cwd": str(proj), "scope": "w1"})
        assert resp.status == 400 and "not running" in (await resp.json())["error"]

    _http(go)


def test_the_pre_review_thread_is_opened_muted(tmp_path):
    """claunch-1a6ol: the workflow opens this reviewer thread by rote, so it
    puts up no notice card for the person."""
    c = FakeClient()
    assert _run(c, tmp_path).status == "posted"
    (opened,) = [call for call in c.posts("/api/threads") if call[1] == "/api/threads"]
    assert opened[2]["muted"] is True


def test_the_thread_writes_declare_the_run_in_the_actor_header(tmp_path):
    """claunch-ra1vt: the daemon judges an actor by its header before a body
    ``session``, so the request carries ``agent:<session>`` -- a caller that
    named another session with --session would otherwise be read as this
    shell's own session."""
    c = FakeClient()
    assert _run(c, tmp_path).status == "posted"
    assert c.actor == "agent:w1"


def test_an_empty_session_declares_nothing(tmp_path):
    """claunch-ra1vt.1: with no session there is nothing to declare. An
    empty ``agent`` header would read as the person anyway and leave a
    declaration that disagrees with the judgement, so the header is set only
    for a named session -- pinned here on the one path that reaches the
    client with a blank session."""
    c = FakeClient()
    out = pre_review.run(session="", reviewer="rv1", issue="claunch-x", phase="plan",
                         client=c, plan_path=str(tmp_path / "none.sqlite3"))
    assert out.status == "skipped" and "no session" in out.why
    assert getattr(c, "actor", None) is None
    assert c.calls == []
