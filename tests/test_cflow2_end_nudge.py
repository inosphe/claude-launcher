"""The end questions stay off the dashboard (claunch-q4cqy.4, 2026-11-12).

A worker's round-end question waits on a person: ``end-decision`` for five
minutes and then ``release-decision`` with no deadline at all. Until
2026-11-12 both handed ``ask-user`` a ``nudge`` instruction, so the driver
raised a card, a notification row and a bell count for them; the user then
asked for the opposite -- these two questions are not worth a notification,
and the gate may stand quietly for as long as it takes.

So both call sites declare ``criteria: [silent]`` (docs/cflow-v2.md's criteria
section: no corner card, no history row, no waiting row, no bell count) and
``end-decision`` passes no ``nudge`` at all. The run page and the terminal
strip still answer both questions -- the gate is not hidden from the person,
only from the notification surfaces.

The other two questions at this place in the round are untouched: the
five-minute plan gate (``closure-choice``) and the round-kind question still
carry their nudge, and the release question keeps its text for the one
instruction that is not about a notification -- the ``claunch hold`` a
re-asked release question must run as its last action (claunch-llfac).

``auto-release`` is reached *after* the deadline has closed the ask, so the
run is owed to nobody there and ``flow_nudge`` is refused
(``daemon/flow_nudge.py``'s ``owed``). Its prompt says so.
"""

from __future__ import annotations

from claude_launcher.cflow2 import layers, runtime

END_SITES = ("settle/end-decision.call", "settle/release-decision.call")
# PR #950 (claunch-umf88.1) added a third question at the same place in the round:
# the plan gate asks pause/skip/reject with a five-minute deadline (one window
# since claunch-kjh99.2; it used to wait 60 seconds first).
CLOSURE_SITE = "settle/closure-choice.call"
# claunch-5h24e.3: the round-kind question an agent hands to the user
# (round-kind-choice's user-delegation) stops the round before any work.
ROUND_KIND_SITE = "round/round-kind-ask.call"
# Still raised on the dashboard. The two end sites are not: they went quiet
# on 2026-11-12 (user), and that is what END_SITES is checked against below.
NUDGING_SITES = (CLOSURE_SITE, ROUND_KIND_SITE)


def _chart():
    return layers.load("improv-worker-v2")


def _scopes(chart):
    return {n.id: n for n in chart.nodes.values()
            if n.type == "scope" and n.get("with_") is not None}


def _literal(value):
    """A ``with_`` value as the text it renders: a plain string is stored in
    the explicit literal form (``{lit: ...}``), and so is anything else whose
    ``$`` must not be read as an expression."""
    return value.get("lit") if isinstance(value, dict) else value


def _criteria(scopes, site):
    raw = (scopes[site].get("with_") or {}).get("criteria")
    return _literal(raw)


def test_the_end_questions_declare_themselves_silent():
    """The step's own declaration is what the dashboard acts on
    (``frontend.ASK_CRITERIA``): `silent` is the word that means "no corner
    card, no history row, no waiting row, no bell count"."""
    scopes = _scopes(_chart())
    for site in END_SITES:
        assert site in scopes, f"{site} is not a call scope any more"
        assert _criteria(scopes, site) == ["silent"], site
        # `deferrable` and `history-only` were what these two carried before
        # they went silent. Both describe a notice that IS shown, so keeping
        # one here would be a second, contradictory statement about the same
        # gate.
        text = str(_criteria(scopes, site))
        assert "deferrable" not in text and "history-only" not in text, site


def test_the_declaration_reaches_the_record_that_decides_the_notice():
    """Reading the definition's text is not enough (claunch-vdjds): the two
    steps pose their question through a shared procedure, whose ``ask-pose``
    is a BRIEF ask. The brief path dropped ``criteria`` in the frontend, so
    this declaration compiled away in silence and the only thing keeping the
    gates quiet was a name match in app.js.

    So this test walks the path the dashboard reads: the scope's ``with:``
    value must survive into the ask node's normalised spec as the param it is
    passed to, and the value must be one ``runtime._ask_criteria_value``
    accepts."""
    chart = _chart()
    scopes = _scopes(chart)
    for site in END_SITES:
        pose = chart.nodes.get(site + "/ask-pose")
        assert pose is not None, f"{site}/ask-pose is not a node any more"
        spec = runtime._ask_spec(pose)
        # The ask poses the question for its caller, so the words arrive as a
        # param; a spec that dropped the key entirely is the defect.
        assert spec.get("criteria_param") == "$params.criteria", site
        errors: list = []
        assert runtime._ask_criteria_value(_criteria(scopes, site), errors) == ["silent"], site
        assert not errors, site


def test_a_brief_ask_whose_criteria_word_is_unknown_fails_loudly():
    """A wrong word must not be dropped: a gate that says nothing is a gate
    that goes back on the dashboard, and nothing would say so."""
    errors: list = []
    assert runtime._ask_criteria_value(["someday"], errors) == []
    assert errors and "someday" in errors[0]


def test_the_end_questions_do_not_ask_the_driver_for_a_nudge():
    """A nudge the step no longer wants would still raise a card: the tool
    writes a request the dashboard draws as one, whatever the criteria say."""
    scopes = _scopes(_chart())
    ending = (scopes[END_SITES[0]].get("with_") or {})
    assert "nudge" not in ending, "end-decision still passes a nudge instruction"
    releasing = _literal((scopes[END_SITES[1]].get("with_") or {}).get("nudge"))
    assert isinstance(releasing, str) and releasing.strip()
    # The release question keeps its one non-notification instruction (the
    # hold after a re-asked question), and says the nudge is not to be called.
    assert "`flow_nudge`를 부르지 않는다" in releasing
    assert "claunch hold $CLAUNCH_SESSION" in releasing


def test_the_other_two_questions_at_this_place_still_nudge():
    """The pairs this change did NOT touch: they still raise themselves."""
    scopes = _scopes(_chart())
    for site in NUDGING_SITES:
        assert site in scopes, f"{site} is not a call scope any more"
        text = _literal((scopes[site].get("with_") or {}).get("nudge"))
        assert isinstance(text, str) and text.strip(), f"{site} passes no nudge text"
        assert "flow_nudge" in text
        # the person has to be told how to answer, not just that something waits
        assert "claunch cflow2 approve" in text
        # ...and neither of them claims to be silent: a step that both nudges
        # and declares itself silent would raise the card it says it will not.
        assert "silent" not in (_criteria(scopes, site) or []), site


def test_no_other_ask_user_call_site_nudges():
    """The rest stay quiet -- coding gate, settle stall, self-improve."""
    scopes = _scopes(_chart())
    nudging = sorted(i for i, n in scopes.items() if "nudge" in (n.get("with_") or {}))
    # `release-decision` still passes text (it is the hold instruction); the
    # list of sites with a `nudge` key is therefore END_SITES[1] plus the two.
    assert nudging == sorted((END_SITES[1],) + NUDGING_SITES)


def test_ask_pose_renders_the_instruction_and_nothing_when_unset():
    chart = _chart()
    poses = [n for n in chart.nodes.values() if n.label == "ask-pose"]
    # one pose per call site and per re-ask
    assert any("end-decision" in n.id for n in poses)
    for n in poses:
        assert "${params.nudge}" in (n.get("prompt") or "")

    template = next(n for n in poses if n.id.endswith("end-decision.call/ask-pose")).get("prompt")
    silent = runtime.render(template, {"params": {"nudge": ""}})
    assert "flow_nudge" not in silent
    told = runtime.render(template, {"params": {"nudge": "call flow_nudge(message) once"}})
    assert "flow_nudge(message) once" in told


def test_auto_release_forbids_a_nudge_where_it_is_refused():
    chart = _chart()
    node = next(n for n in chart.nodes.values() if n.label == "auto-release")
    prompt = node.get("prompt") or ""
    # a nudge here is refused: the deadline closed the ask (runtime._cancel_children)
    assert "flow_nudge" in prompt
    assert "여기서 `flow_nudge`를 부르지 않는다" in prompt
    assert "기한 초과" in prompt
    # ...and the fact still reaches the person, through the next question
    assert "release-decision" in prompt
