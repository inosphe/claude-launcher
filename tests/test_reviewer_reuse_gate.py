"""A reviewer the worker did not spawn is used only once a person says so
(claunch-7yo1g).

The rule under test. ``reviewer-ensure`` reports who the next ``peer-review``
question reaches first (``relation``, ``orphan_of``). When that is a sibling's
or an ancestor's reviewer, procedure ``reviewer-reuse`` opens a person-only
gate -- accept / reject, 300 seconds, silence counts as accept -- and says on
the card when the reviewer is an orphan. A reject spawns this session's own
child reviewer. The invariant: the path where no reviewer was found and one was
spawned (and a child reviewer reused) never opens the gate.

The run built here takes the nodes and procedures from the canonical
``improv-worker-v2.yaml`` itself, so a change there is what these tests see.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

import claude_launcher
from claude_launcher.cflow import responders
from claude_launcher.cflow2 import asks, frontend, runtime

WF_DIR = Path(claude_launcher.__file__).parent / "workflows" / "v2"
V2 = WF_DIR / "improv-worker-v2.yaml"
RRC = WF_DIR / "review-request-common.yaml"
T0 = 1_000_000.0
GATES = ("reviewer-reuse-gate", "reviewer-reuse-gate-orphan")


def _doc():
    return yaml.load(V2.read_text(encoding="utf-8"), Loader=frontend._Loader)


def _flow(*, pre=False, seed_gate=None):
    doc = _doc()
    nodes = {name: doc["nodes"][name] for name in GATES}
    keep = ("title", "returns")
    for name in ("reviewer-ensure", "reviewer-reuse-spawn"):
        nodes[name] = {k: v for k, v in doc["nodes"][name].items() if k in keep}
        nodes[name]["prompt"] = name
    nodes["after"] = {"prompt": "after"}
    data = {"claim": {"issue": "claunch-probe", "how": "claimed"},
            "pre_review": doc["data"]["pre_review"],
            "reviewer_gate": seed_gate or doc["data"]["reviewer_gate"]}
    call = {"call": "reviewer-reuse"}
    if pre:
        call["with"] = {"pre": True}
    return {
        "cflow": 2, "name": "reviewer-reuse-probe",
        "data": data,
        "nodes": nodes,
        "procedures": {name: doc["procedures"][name]
                       for name in ("reviewer-reuse", "reviewer-remember")},
        "body": [{"seq": ["reviewer-ensure"], "bind": "pre_review"} if pre
                 else "reviewer-ensure", call, "after"],
    }


class Run:
    def __init__(self, tmp_path, **kw):
        self.kw = {"cwd": str(tmp_path), "scope": "w"}
        chart = frontend.compile_text(json.dumps(_flow(**kw), ensure_ascii=False))
        self.st = runtime.start(chart, caps={}, now=T0, **self.kw)

    def ensure(self, value):
        self.st = runtime.report(self.st["tasks"][0]["instance"], "ok", value, now=T0 + 1,
                                 **self.kw)
        return self.st

    def status(self, now=T0 + 2):
        return runtime.status(now=now, **self.kw)

    def labels(self, st=None):
        st = st or self.st
        return [t["label"] for t in st.get("tasks") or []] + \
               [a["label"] for a in st.get("asks") or []]

    def data(self):
        return runtime.RunStore(self.kw["cwd"], self.kw["scope"]).load_state()["data"]


SIBLING = {"code": 0, "reviewer": "s10-rev", "relation": "sibling", "orphan_of": ""}


# -- the invariant: no gate on the spawn path, nor for a child reviewer --------


def test_spawned_because_none_was_found_opens_no_gate(tmp_path):
    r = Run(tmp_path)
    st = r.ensure({"code": 1, "reviewer": "s99", "relation": "descendant"})
    assert r.labels(st) == ["after"]
    assert not st.get("asks")


@pytest.mark.parametrize("value", [
    {"code": 0, "reviewer": "s99", "relation": "descendant"},
    {"code": 2, "reviewer": None},
    # an older agent's report without the new fields keeps the old behaviour
    {"code": 0, "reviewer": "s10-rev"},
])
def test_no_gate_unless_a_sibling_or_ancestor_was_found(tmp_path, value):
    r = Run(tmp_path)
    st = r.ensure(value)
    assert r.labels(st) == ["after"]


# -- found: the gate opens for a person ----------------------------------------


@pytest.mark.parametrize("relation", ["sibling", "ancestor"])
def test_a_found_sibling_or_ancestor_opens_the_person_gate(tmp_path, relation):
    r = Run(tmp_path)
    st = r.ensure({**SIBLING, "relation": relation})
    ask = st["asks"][0]
    assert ask["label"] == "reviewer-reuse-gate"
    assert ask["urgent"] is True
    assert [o["name"] for o in ask["options"]] == ["accept", "reject"]
    assert "`s10-rev`" in ask["prompt"]
    assert f"`{relation}`" in ask["prompt"]
    assert "고아" not in ask["prompt"].split("## 선택지")[0]
    # the body is the card's own text: an ask prompt does not expand ${frag:}
    assert "${" not in ask["prompt"]
    # nobody but a person answers it
    assert ask["asked"] == [] and ask["route"] == []


def test_an_orphan_is_named_on_the_card(tmp_path):
    r = Run(tmp_path)
    st = r.ensure({**SIBLING, "orphan_of": "s7"})
    ask = st["asks"][0]
    assert ask["label"] == "reviewer-reuse-gate-orphan"
    assert "**이 리뷰어는 고아다**" in ask["prompt"]
    assert "`s7`" in ask["prompt"]
    assert "`s10-rev`" in ask["prompt"] and "${" not in ask["prompt"]


def test_accept_goes_on_and_is_remembered(tmp_path):
    r = Run(tmp_path)
    st = r.ensure(SIBLING)
    st = asks.human_approve(st["asks"][0]["instance"], decision="accept", nudge_fn=lambda *a: None,
                            now=T0 + 2, **r.kw)
    assert r.labels(st) == ["after"]
    assert r.data()["reviewer_gate"] == {"accepted": "s10-rev"}


def test_an_accepted_reviewer_is_not_asked_again_in_the_run(tmp_path):
    r = Run(tmp_path, seed_gate={"accepted": "s10-rev"})
    st = r.ensure(SIBLING)
    assert r.labels(st) == ["after"]
    # another reviewer is asked about
    r2 = Run(tmp_path / "b", seed_gate={"accepted": "s10-rev"})
    st = r2.ensure({**SIBLING, "reviewer": "s11-rev"})
    assert st["asks"][0]["label"] == "reviewer-reuse-gate"


def test_silence_is_accept_but_is_not_remembered(tmp_path):
    r = Run(tmp_path)
    r.ensure(SIBLING)
    assert r.status(now=T0 + 200).get("asks")
    st = r.status(now=T0 + 1 + 301)
    assert r.labels(st) == ["after"]
    assert r.data()["reviewer_gate"] == {"accepted": None}


def test_reject_spawns_a_child_reviewer(tmp_path):
    r = Run(tmp_path)
    st = r.ensure(SIBLING)
    st = asks.human_approve(st["asks"][0]["instance"], decision="reject", reason="no",
                            nudge_fn=lambda *a: None, now=T0 + 2, **r.kw)
    assert r.labels(st) == ["reviewer-reuse-spawn"]
    st = runtime.report(st["tasks"][0]["instance"], "ok",
                        {"code": 0, "reviewer": "s99", "relation": "descendant"},
                        now=T0 + 3, **r.kw)
    assert r.labels(st) == ["after"]
    assert r.data()["reviewer_gate"]["accepted"] is None


def test_on_the_pre_review_path_the_new_child_is_bound_to_pre_review(tmp_path):
    r = Run(tmp_path, pre=True)
    st = r.ensure(SIBLING)
    assert r.data()["pre_review"]["reviewer"] == "s10-rev"
    st = asks.human_approve(st["asks"][0]["instance"], decision="reject", reason="no",
                            nudge_fn=lambda *a: None, now=T0 + 2, **r.kw)
    runtime.report(st["tasks"][0]["instance"], "ok",
                   {"code": 0, "reviewer": "s99", "relation": "descendant"},
                   now=T0 + 3, **r.kw)
    assert r.data()["pre_review"]["reviewer"] == "s99"


# -- the canonical chart wires it at both sites --------------------------------


def _calls_of(tree, name, out=None):
    out = [] if out is None else out
    if isinstance(tree, dict):
        if tree.get("call") == name:
            out.append(tree)
        for v in tree.values():
            _calls_of(v, name, out)
    elif isinstance(tree, list):
        for v in tree:
            _calls_of(v, name, out)
    return out


def test_both_reviewer_ensure_sites_are_followed_by_the_gate():
    doc = _doc()
    sites = _calls_of(doc, "reviewer-reuse")
    # the landing's submit and the initial_reviewer pre-review
    assert len(sites) == 2, sites
    assert sorted(bool((s.get("with") or {}).get("pre")) for s in sites) == [False, True]
    # and the chart compiles with them
    frontend.compile_file(V2)


def test_reviewer_ensure_reports_relation_and_orphan():
    doc = _doc()
    assert doc["nodes"]["reviewer-ensure"]["returns"]["ok"] == {
        "code": "int", "reviewer": "str?", "profile": "str?",
        "relation": "str?", "orphan_of": "str?"}
    steps = yaml.safe_load(RRC.read_text(encoding="utf-8"))["fragments"]["reviewer-ensure-steps"]
    flat = " ".join(steps.split())
    assert "`relation`에 `first.relation`을, `orphan_of`에 `first.orphan_of`를" in flat


# -- responders: who the ask reaches first, and whether it is an orphan --------


def _member(handle, role="reviewer"):
    return responders.Responder(session=f"s-{handle}", handle=handle, role=role,
                                local=True, reachability="idle")


ASKED = """
cflow: 2
name: t
nodes:
  peer-review:
    prompt: p
    ask:
      prompt: review?
      from:
        - {role: reviewer, scope: descendant}
        - {role: reviewer, scope: sibling, connect: true}
        - {role: reviewer, scope: ancestor}
      otherwise: human
body: [peer-review]
"""


def _who(tmp_path, pool):
    chart = frontend.compile_text(ASKED)
    runtime.start(chart, cwd=str(tmp_path), scope="w1", caps={}, now=T0, driver="w1", mesh="m")
    return asks.who_answers("peer-review", role="reviewer", cwd=str(tmp_path), scope="w1",
                            pool_fn=lambda **_: pool)


def test_who_answers_names_the_first_responder_and_its_orphan_mark(tmp_path):
    pool = responders.Pool(
        mesh="m", me="w1", members={"rev-a": _member("rev-a"), "boss": _member("boss")},
        reachable={"rev-a", "boss"}, siblings={"rev-a"}, ancestors=["boss"],
        orphans={"rev-a"}, orphan_of={"rev-a": "s7"})
    seen = _who(tmp_path, pool)
    assert seen["first"] == {"handle": "rev-a", "session": "s-rev-a", "relation": "sibling",
                             "orphan": True, "orphan_of": "s7",
                             "candidate": seen["groups"][1]["candidate"]}
    assert seen["groups"][1]["orphans"] == {"rev-a": "s7"}
    assert seen["groups"][2]["sessions"] == {"boss": "s-boss"}
    assert seen["groups"][2]["orphans"] == {}


def test_who_answers_first_is_none_when_nobody_answers(tmp_path):
    pool = responders.Pool(mesh="m", me="w1", members={}, reachable=set())
    seen = _who(tmp_path, pool)
    assert seen["first"] is None and seen["resolves"] is False


def test_the_pool_carries_each_orphans_lost_parent():
    info = {"name": "m", "members": [
        {"handle": "w1", "session": "w1", "role": "worker", "local": True},
        {"handle": "rev", "session": "s-rev", "role": "reviewer", "local": True,
         "parent": "", "orphan_of": "s7"},
    ]}
    pool = responders._pool_from(info, "w1")
    assert pool.orphans == {"rev"}
    assert pool.orphan_of == {"rev": "s7"}


def test_the_text_listing_keeps_its_head_and_adds_session_and_orphan():
    from claude_launcher import cli_cflow2

    group = {"relations": {"rev": "sibling", "boss": "ancestor"},
             "sessions": {"rev": "s-rev", "boss": "boss"},
             "orphans": {"rev": "s7"}}
    assert cli_cflow2._responder_label(group, "rev") == \
        "rev (sibling) [session s-rev] [orphan of s7]"
    # a handle that is its own session name adds nothing
    assert cli_cflow2._responder_label(group, "boss") == "boss (ancestor)"
