"""Adopting an existing board issue (``issues[].beads``) and where ``todos``
is written (claunch-e6iew §1 and §5).

The rules, one test each:

* a spec without ``beads:`` behaves as before, and ``todos`` lands in a new
  issue's body as ``## 할 일``;
* an adopted issue is *not created* and *not rewritten*: its body, its
  external ref and its dependency edges stay the owner's, and only the
  assignee is written — once;
* running the same import twice writes nothing the second time, comments
  included (the completion-evidence bar names this directly);
* ``todos`` on an adopted issue is checked, not written: present, no
  warning; absent, a warning, and the body is still untouched.
"""

from __future__ import annotations

import copy

import pytest
import yaml

from claude_launcher import workspec, workspec_import as wi
from test_workspec_import import FakeBackend


class AdoptBackend(FakeBackend):
    """A board that already holds one issue the spec will adopt.

    ``t-100`` stands in for the issue gds6's issue-gen minted: it has its own
    body and its own ``external_ref``, and the import must not touch either.
    """

    def __init__(self, body: str = "## 목표\n기존 이슈\n"):
        super().__init__()
        self.issues["t-100"] = {
            "id": "t-100", "assignee": None, "deps": ["t-existing"],
            "comments": [], "body": body,
            # The owner's ref, which br keeps unique per issue
            # (claunch-7r1qr.1): overwriting it breaks their ledger lookup.
            "external_ref": "gds6-ledger:W-adopt",
            "labels": ["gds6-export"],
        }

    def find_issues(self, label):
        # The adopted issue carries none of the spec's labels; a lookup must
        # not stumble onto it through the external-ref map.
        return {i["external_ref"]: i for i in self.issues.values()
                if label in i.get("labels", [])}

    def create_issue(self, **kw):
        iid = super().create_issue(**kw)
        self.issues[iid]["body"] = kw.get("description", "")
        return iid

    def issue_body(self, issue):
        return str(self.issues[issue].get("body") or "")

    def assignee(self, issue):
        return str(self.issues[issue].get("assignee") or "")


def _spec(**issue_overrides) -> dict:
    """A minimal valid spec: one worker holding issues.

    With an override the single issue carries it. The adoption tests that
    need an *assignee action* (not just the spawn's issue) pass a second
    issue, because the plan hands an agent its first issue through the
    spawn and only the rest through ``assign`` — see ``_two_issues``.
    """
    doc = {
        "spec": 1, "name": "adopt-demo",
        "workspace": "shelter-zero",
        "mesh": {"mode": "new"},
        "leader": {"mode": "shared", "shared": {"candidates": ["s29"]}},
        "agents": [{"id": "w1", "kind": "worker"}],
        "issues": [{
            "key": "W1", "type": "task", "title": "the work",
            "assignee": "w1",
            **issue_overrides,
        }],
    }
    return doc


def _two_issues(**adopted_overrides) -> dict:
    """Two issues for one worker: the first rides the spawn, the second goes
    through ``_do_assign`` — the path the adopted-issue bug lived on."""
    doc = _spec()
    doc["issues"] = [
        {"key": "FIRST", "type": "task", "title": "first", "assignee": "w1",
         "priority": 1},
        {"key": "SECOND", "type": "task", "title": "second", "assignee": "w1",
         "priority": 2, **adopted_overrides},
    ]
    return doc


def _run(doc, fb, *, leader="shared:s29"):
    return wi.execute(doc, fb, leader_choice=leader, base_dir="/ws")


# --------------------------------------------------------------------------- #
# todos on a new issue
# --------------------------------------------------------------------------- #

def test_todos_lands_in_a_new_issue_body_as_a_section():
    fb = FakeBackend()
    doc = _spec(todos=["read the spec", "write the handler"])
    _run(doc, fb)
    created = [i for i in fb.issues.values()
               if i.get("external_ref") == "spec:adopt-demo:W1"]
    assert created, "the issue was not created"
    body = created[0]["description"]
    assert "## 할 일" in body
    assert "- read the spec" in body and "- write the handler" in body


def test_no_todos_means_no_section():
    """Absent key, old behaviour: nothing added to the body."""
    fb = FakeBackend()
    _run(_spec(), fb)
    created = [i for i in fb.issues.values()
               if i.get("external_ref") == "spec:adopt-demo:W1"]
    assert "## 할 일" not in created[0]["description"]


# --------------------------------------------------------------------------- #
# adoption
# --------------------------------------------------------------------------- #

def test_adopting_creates_nothing_and_leaves_the_issue_alone():
    fb = AdoptBackend()
    before = copy.deepcopy(fb.issues["t-100"])
    doc = _two_issues(beads="t-100")
    log = _run(doc, fb)
    # Nothing was created for SECOND; the board still has exactly the one
    # adopted issue (plus the one the spec did create, FIRST).
    assert "t-100" in fb.issues
    assert not [i for i in fb.issues.values()
                if i.get("external_ref") == "spec:adopt-demo:SECOND"]
    # Body, ref and labels are the owner's and are untouched.
    assert fb.issues["t-100"]["body"] == before["body"]
    assert fb.issues["t-100"]["external_ref"] == before["external_ref"]
    assert fb.issues["t-100"]["labels"] == before["labels"]
    # No dependency edge was added either.
    assert fb.issues["t-100"]["deps"] == before["deps"]
    assert not [c for c in fb.calls if c[0] == "add_dep"]
    # The assignee is the one thing written, and it was written once — this
    # is the path the bug lived on: the old `_do_assign` looked the issue up
    # by `spec:<name>:<key>` again, found nothing for an adopted issue (it
    # has no such ref), and rewrote the assignee on every rerun.
    assigns = [c for c in fb.calls if c[0] == "assign" and c[1] == "t-100"]
    # the session is ``<mesh>-<handle>`` (claunch-exo1o)
    assert len(assigns) == 1 and assigns[0][2] == "spec-adopt-demo-w1"
    assert fb.issues["t-100"]["assignee"] == "spec-adopt-demo-w1"
    adopted = [r for r in log if r["result"] == wi.ADOPTED]
    assert adopted and adopted[0]["what"] == "SECOND"


def test_the_plan_carries_the_id_not_a_creation_action():
    """The dry run must show an adoption, not an issue to create — an
    executor reading ``external_ref`` off this action would stamp a ref onto
    an issue whose owner minted its own."""
    acts = workspec.plan(_spec(beads="t-100"), "shared:s29")
    issue_acts = [a for a in acts if a["do"] == "issue" and a["key"] == "W1"]
    assert len(issue_acts) == 1
    assert issue_acts[0]["beads"] == "t-100"
    assert "external_ref" not in issue_acts[0]
    assert "labels" not in issue_acts[0]


def test_a_blocked_by_on_an_adopted_issue_is_not_planned_as_a_dep():
    """The deps of an adopted issue belong to its owner, so the plan must
    carry no dep action for it even when the spec names one. The dep is
    named here for real: an empty ``blocked_by`` would let a plan that
    emits dep actions pass this assertion vacuously."""
    doc = _two_issues(beads="t-100", blocked_by=["FIRST"])
    assert workspec.validate(doc) == []
    acts = workspec.plan(doc, "shared:s29")
    deps = [a for a in acts if a["do"] == "dep"]
    assert deps == [], deps
    # And the *created* issue's own deps still get an action, so this is a
    # skip for adopted issues, not a skip for every dep.
    doc2 = _spec()
    doc2["issues"].append({"key": "W2", "type": "task", "title": "second",
                           "assignee": "w1", "blocked_by": ["W1"]})
    acts2 = workspec.plan(doc2, "shared:s29")
    assert [a for a in acts2 if a["do"] == "dep"], acts2


def test_running_the_adoption_twice_writes_nothing_the_second_time():
    """The completion-evidence bar, in full: create 0, body/ref/label as they
    were, assignee written once, and **no comment added**."""
    fb = AdoptBackend()
    doc = _two_issues(beads="t-100")
    _run(doc, fb)
    comments_after_first = len(fb.issues["t-100"]["comments"])
    calls_after_first = len(fb.calls)
    _run(doc, fb)
    assert fb.issues["t-100"]["comments"][:comments_after_first] == \
        fb.issues["t-100"]["comments"]
    assert len(fb.issues["t-100"]["comments"]) == comments_after_first
    # So no new board write at all on the second run.
    assert fb.calls[calls_after_first:] == []


# --------------------------------------------------------------------------- #
# todos on an adopted issue: checked, never written
# --------------------------------------------------------------------------- #

def test_todos_present_in_an_adopted_issue_is_reported_plainly():
    fb = AdoptBackend(body="## 목표\n기존\n\n## 할 일\n- read the spec\n")
    log = _run(_two_issues(beads="t-100", todos=["read the spec"]), fb)
    adopted = [r for r in log if r["result"] == wi.ADOPTED]
    assert adopted and "not in the adopted issue's body" not in adopted[0]["detail"]


def test_todos_absent_from_an_adopted_issue_warns_and_does_not_write():
    """The body belongs to gds6's issue-gen; the import says what is missing
    and stops there. That is the difference from a created issue, where the
    import owns the body and writes the section."""
    fb = AdoptBackend(body="## 목표\n기존 이슈\n")
    before = fb.issues["t-100"]["body"]
    log = _run(_two_issues(beads="t-100", todos=["read the spec"]), fb)
    assert fb.issues["t-100"]["body"] == before
    assert not [c for c in fb.calls if c[0] == "comment"]
    adopted = [r for r in log if r["result"] == wi.ADOPTED]
    assert adopted and "todos not in the adopted issue's body" in adopted[0]["detail"]
    assert "1 of 1" in adopted[0]["detail"]


def test_a_dep_on_an_adopted_issue_is_skipped_not_written():
    """``_do_dep`` refuses an edge against an adopted issue even if one
    reaches it — defence in depth over the plan's own skip."""
    fb = AdoptBackend()
    imp = wi.Importer(_spec(beads="t-100"), fb, base_dir="/ws")
    imp.ids["W1"] = "t-100"
    imp._adopted.add("W1")
    imp.ids["OTHER"] = "t-other"
    imp._do_dep({"do": "dep", "issue": "W1", "blocked_by": "OTHER"})
    assert not [c for c in fb.calls if c[0] == "add_dep"]
    assert imp.log[-1]["result"] == wi.SKIPPED


# --------------------------------------------------------------------------- #
# the key contract
# --------------------------------------------------------------------------- #

def test_beads_must_be_one_id_and_todos_a_list_of_strings():
    """Type errors are validation errors, not board errors: the line names
    the key and the line locator can point the editor at it."""
    bad_beads = _spec(beads=["t-100"])
    errs = workspec.validate(bad_beads)
    # ``_shape`` reports a list where a scalar belongs before ``validate``
    # reaches the id check — either wording names the key, which is what the
    # editor's line locator needs.
    assert any("beads" in e for e in errs), errs
    assert any("must be a string" in e for e in errs), errs

    bad_todos = _spec(todos="read it")
    errs = workspec.validate(bad_todos)
    # ``_shape`` runs before the per-issue walk, so it names the item by
    # index rather than by key; the YAML line locator resolves either way.
    assert any(".todos" in e and "list of strings" in e for e in errs), errs

    # An id with nothing of a bead id in it is refused where it is written.
    errs = workspec.validate(_spec(beads="/not/an/id"))
    assert any("issues.W1.beads" in e and "not a beads id" in e for e in errs)

    # The dotted child shape br mints is accepted.
    assert workspec.validate(_spec(beads="gds6-sdf2.1")) == []


def test_unknown_key_rejection_still_works():
    """The new keys are added to the allow-set, not to a blanket accept."""
    doc = _spec()
    doc["issues"][0]["totally_not_a_key"] = 1
    errs = workspec.validate(doc)
    assert any("unknown key(s) totally_not_a_key" in e for e in errs)
