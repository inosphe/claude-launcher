"""The landing precheck: what ``POST /api/sessions/check`` grades, and why.

The route exists so a create can be asked about *before* it is made
(claunch-lrdva), and its whole value is the split between two grades that an
operator (or an agent) must treat differently:

* a **warning** is "the request is fine, and nobody would take this session's
  landing request" — creatable, and dismissible once seen. That silent failure
  is claunch-od1mx and claunch-yz8ns, where a reviewed PR went nowhere because
  the routing had no target and nothing said so.
* an **error** is "the walk could not be decided" — a mesh membership or a run
  slot that could not be read. That is not a session with no receiver, and it
  cannot be dismissed: acting on "nobody checked" as if it were "there is
  nobody" is the guess this grade exists to refuse.

The tests drive :func:`onboard.landing_precheck` through a fake Router rather
than a live daemon, because the branch under test is the *classification*, and
the routing rules underneath it already have their own module
(``test_landing_route.py``). What must hold here is that each shape of
:class:`landing_route.Target` maps to exactly one grade.
"""

from __future__ import annotations

import pytest

from claude_launcher.daemon import landing_route, onboard


@pytest.fixture(autouse=True)
def _readable_git(monkeypatch):
    """A cwd whose repository reads as real.

    :func:`onboard.landing_precheck` refuses to walk a directory with no git,
    and that refusal is its own test — every other test wants past it."""
    from claude_launcher.cflow import landing as cflow_landing

    monkeypatch.setattr(cflow_landing, "common_dir", lambda cwd: "/repo/.git")


class _Router:
    """A Router whose ``stacked``/``independent`` answer is handed in, so the
    test states the Target shape it is classifying."""

    def __init__(self, target, *, raises=None):
        self.target = target
        self.raises = raises
        self.parents: dict = {}
        self.seen: list = []

    def stacked(self, cwd, scope):
        self.seen.append(("stacked", cwd, scope))
        if self.raises:
            raise self.raises
        return self.target

    def independent(self, cwd, scope, parent=None):
        self.seen.append(("independent", cwd, scope, parent))
        if self.raises:
            raise self.raises
        return self.target


def _precheck(monkeypatch, target, *, relation="independent", raises=None,
              parent="", body=None):
    router = _Router(target, raises=raises)
    monkeypatch.setattr(onboard, "_landing_target_router", lambda *a: router)
    return onboard.landing_precheck(
        object(), object(), cwd="/w", name="w1", parent=parent,
        relation=relation, body=body), router


def _holder():
    return landing_route.Holder(cwd="/repo", run=None, main=True)


# ── the ordinary case: a receiver was resolved ──


def test_a_resolved_receiver_grades_nothing(monkeypatch):
    target = landing_route.Target(owner="s29", holder=_holder())
    out, _ = _precheck(monkeypatch, target)
    assert out["level"] == onboard.PRECHECK_NONE
    assert out["owner"] == "s29"
    assert onboard.precheck_message(out, "w1") == ""


def test_a_demoted_stacked_target_keeps_its_note(monkeypatch):
    """A stacked request demoted to the leader has a receiver, so it is not a
    warning — but the demotion is carried in the result, because it is the
    difference between the request going to a parent and going to a leader."""
    target = landing_route.Target(
        owner="s29", holder=_holder(),
        demoted=landing_route.demotion("s29", "this session has no parent session"))
    out, router = _precheck(monkeypatch, target, relation="stacked")
    assert out["level"] == onboard.PRECHECK_NONE
    assert "demoted" in out
    assert router.seen[0][0] == "stacked"


# ── the warning: nobody would take the request ──


def test_no_receiver_is_a_warning(monkeypatch):
    target = landing_route.Target(why="no direct ancestor can take the landing")
    out, _ = _precheck(monkeypatch, target)
    assert out["level"] == onboard.PRECHECK_WARNING
    assert out["owner"] is None
    message = onboard.precheck_message(out, "w1")
    assert "'w1'" in message
    # The message says the session is still creatable and names the failure it
    # is guarding against — an operator reading it has to know that carrying
    # on is allowed, and what will happen if they do.
    assert "claunch-od1mx" in message
    assert "still be created" in message


# ── the error: the walk could not be decided ──


def test_an_undecidable_walk_is_an_error_not_a_warning(monkeypatch):
    """``Target.undecidable`` means the walk stopped on a fact it could not
    establish. Grading that a warning would let a caller dismiss it, which is
    the one thing the grade exists to prevent."""
    target = landing_route.Target(
        why="the worker's mesh membership could not be read",
        undecidable=True)
    out, _ = _precheck(monkeypatch, target)
    assert out["level"] == onboard.PRECHECK_ERROR
    assert out["undecidable"] is True
    message = onboard.precheck_message(out, "w1")
    assert "could not be checked" in message
    assert "cannot be dismissed" in message


def test_a_walk_that_raises_is_an_error_rather_than_a_create_failure(monkeypatch):
    """The precheck sits on a create path: a Router that throws must not turn
    into a 500 on a request that was fine. It becomes the same undecidable
    error the walk itself would have produced."""
    out, _ = _precheck(monkeypatch, None, raises=RuntimeError("slot table corrupt"))
    assert out["level"] == onboard.PRECHECK_ERROR
    assert out["undecidable"] is True
    assert "slot table corrupt" in out["why"]


def test_a_directory_with_no_repository_is_an_error(monkeypatch):
    """The route would take a queue in any repository, and naming one is a
    guess about a repository the session is not in — so it is undecidable,
    not 'no receiver'."""
    from claude_launcher.cflow import landing as cflow_landing

    monkeypatch.setattr(cflow_landing, "common_dir", lambda cwd: None)
    out, router = _precheck(monkeypatch, landing_route.Target(owner="s29"))
    assert out["level"] == onboard.PRECHECK_ERROR
    assert "no git repository" in out["why"]
    # And the Router was never walked: there is nothing to walk it for.
    assert router.seen == []


# ── not applicable: a session that files no landing request ──


def test_a_session_with_no_relation_is_not_checked_at_all(monkeypatch):
    """A session that starts no v2 run (or a run declaring no relation) files
    no landing request. Checking it would warn about a queue it was never
    going to use, which an operator reads as a defect in the create."""
    out, router = _precheck(monkeypatch, landing_route.Target(why="none"), relation="")
    assert out["applicable"] is False
    assert out["level"] == onboard.PRECHECK_NONE
    assert router.seen == []
    assert onboard.precheck_message(out, "w1") == ""


def test_the_relation_of_a_start_input_is_read_off_the_body(monkeypatch):
    """A create that carries start inputs says which relation it will run
    under; a caller that has not built a plan passes the body."""
    target = landing_route.Target(owner="s29", holder=_holder())
    out, router = _precheck(
        monkeypatch, target, relation="",
        body={"cflow_inputs": {"relation": "stacked"}})
    assert out["applicable"] is True
    assert out["relation"] == "stacked"
    assert router.seen[0][0] == "stacked"


def test_an_unknown_relation_is_not_walked(monkeypatch):
    """Anything that is not one of the two declared relations means the
    session files no landing request — the Router would otherwise read it as
    independent by falling through."""
    out, router = _precheck(monkeypatch, landing_route.Target(owner="s29"),
                            relation="sideways")
    assert out["applicable"] is False
    assert router.seen == []


# ── the router is told the parent a child does not carry yet ──


def test_a_stated_parent_reaches_the_ancestor_walk(monkeypatch):
    """A spawn's child is not on the manager's roster at the join, so the
    parent the caller states is what the ancestor walk starts from
    (``Router.parents``). Without it a stacked child looks like a root."""
    target = landing_route.Target(owner="s29", holder=_holder())
    _, router = _precheck(monkeypatch, target, relation="stacked", parent="p")
    assert router.parents == {"w1": "p"}
