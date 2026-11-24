"""Milestone specs: the ``planner`` block, the milestone epic, fingerprints
and the rerun checks that refuse a diverged spec before any board write
(claunch-workspec-ready-dispatcher-uegb4.1).

Each test is written so that undoing the rule it covers turns it red: the
board writes are counted on the fake backend, not inferred from the log.
"""

from __future__ import annotations

import copy

import pytest

from claude_launcher import cli_spec, workspec, workspec_import as wi

from test_workspec_import import FakeBackend


class Board(FakeBackend):
    """The import's fake board, with statuses (``find_issues`` returns the
    rows themselves, as br's list does)."""

    def status(self, issue):
        return str(self.issues[issue].get("status") or "open")

    def writes(self):
        return [c for c in self.calls if c[0] in (
            "create_issue", "add_dep", "comment", "assign")]


PLANNER = {
    "format": 1, "kind": "gds6", "server": "http://127.0.0.1:4317",
    "workspace": "shelter-zero", "project": "shelter", "milestone": "M1",
    "repo": "/work/shelter", "base_branch": "master",
    "integration_branch": "milestone/shelter-M1", "command": "gds6-work",
}


def milestone_spec() -> dict:
    return {
        "spec": 1, "name": "shelter-m1", "title": "shelter M1",
        "workspace": "w", "leader": {"mode": "none"},
        "planner": copy.deepcopy(PLANNER),
        "issues": [
            {"key": "milestone", "type": "epic", "title": "shelter M1"},
            {"key": "F1", "title": "frame 1", "parent": "milestone",
             "fingerprint": "rules:a,b@v1"},
            {"key": "F2", "title": "frame 2", "parent": "milestone",
             "fingerprint": "rules:c@v1", "blocked_by": ["F1"]},
            {"key": "check", "type": "chore", "title": "한 판 확인",
             "parent": "milestone", "assignee": "human",
             "blocked_by": ["F1", "F2"]},
        ],
    }


def add_scope(doc: dict, key: str, fingerprint: str, at: int = 3) -> dict:
    """A scope added to ``doc``, and to the human check's ``blocked_by`` (a
    milestone spec's check waits for every scope)."""
    scope = {"key": key, "title": f"frame {key}", "parent": "milestone",
             "fingerprint": fingerprint}
    doc["issues"].insert(at, scope)
    check = next(i for i in doc["issues"] if i["key"] == "check")
    check["blocked_by"] = list(check["blocked_by"]) + [key]
    return scope


def by_ref(fb):
    return {i["external_ref"]: i for i in fb.issues.values()}


# --------------------------------------------------------------------------- #
# format
# --------------------------------------------------------------------------- #

def test_a_milestone_spec_validates():
    assert workspec.validate(milestone_spec()) == []


def test_planner_needs_every_required_field():
    doc = milestone_spec()
    del doc["planner"]["integration_branch"]
    doc["planner"]["format"] = "1"
    errs = workspec.validate(doc)
    assert "planner.integration_branch: required, a non-empty string" in errs
    assert "planner.format: required, an integer" in errs


def test_a_milestone_spec_without_a_planner_command_validates():
    """Planner contract v2 (claunch-n73rk): the scope workflow calls the
    planner's HTTP endpoints itself, so ``command`` is carried when present
    and not required."""
    doc = milestone_spec()
    del doc["planner"]["command"]
    assert workspec.validate(doc) == []


@pytest.mark.parametrize("key", ["token", "api_key", "apiKey", "password",
                                 "auth", "private_key", "client_secret"])
def test_planner_refuses_credential_keys(key):
    doc = milestone_spec()
    doc["planner"]["extra"] = {key: "x"}
    errs = workspec.validate(doc)
    assert any(e.startswith(f"planner.extra.{key}: credentials") for e in errs)


def test_planner_keeps_unknown_non_credential_keys():
    doc = milestone_spec()
    doc["planner"]["author"] = "gds6"          # "auth" only as a substring
    doc["planner"]["frames"] = ["f1", "f2"]
    assert workspec.validate(doc) == []


def test_planner_refuses_userinfo_in_the_server_address():
    doc = milestone_spec()
    doc["planner"]["server"] = "https://me:pw@gds6.local"
    assert any(e.startswith("planner.server:") for e in workspec.validate(doc))


def test_spec_check_cli_refuses_a_missing_planner_field(tmp_path, capsys):
    import argparse

    import yaml
    doc = milestone_spec()
    del doc["planner"]["repo"]
    doc["planner"]["token"] = "abc"
    path = tmp_path / "m.yaml"
    path.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")
    assert cli_spec._cmd_check(argparse.Namespace(file=str(path))) == 1
    out = capsys.readouterr()
    text = out.out + out.err
    assert "planner.repo" in text and "planner.token" in text


def test_a_planner_spec_needs_its_milestone_epic():
    doc = milestone_spec()
    doc["issues"][0]["key"] = "epic"
    for it in doc["issues"][1:]:
        it["parent"] = "epic"
    errs = workspec.validate(doc)
    assert any("needs an epic of key 'milestone'" in e for e in errs)


def test_every_created_issue_hangs_directly_under_the_milestone():
    doc = milestone_spec()
    del doc["issues"][1]["parent"]
    assert "issues.F1.parent: must be 'milestone' in a spec with planner" \
        in workspec.validate(doc)


def test_an_empty_fingerprint_is_refused():
    doc = milestone_spec()
    doc["issues"][1]["fingerprint"] = " "
    assert any(e.startswith("issues.F1.fingerprint: empty")
               for e in workspec.validate(doc))


# --------------------------------------------------------------------------- #
# import: what the board records
# --------------------------------------------------------------------------- #

def test_import_records_the_planner_on_the_milestone_epic_and_fingerprints():
    fb = Board()
    wi.execute(milestone_spec(), fb)
    refs = by_ref(fb)
    epic = refs["spec:shelter-m1:milestone"]
    assert epic["type"] == "epic" and epic["parent"] is None
    assert wi.recorded_planner(epic["description"]) == PLANNER
    f1 = refs["spec:shelter-m1:F1"]
    assert f1["parent"] == epic["id"]
    assert wi.recorded_fingerprint(f1["description"]) == "rules:a,b@v1"


def test_the_work_values_a_gds6_export_carries_reach_the_epic_and_the_fleet_pick():
    """claunch-mrfkg SCOPE ADD (R3): an export that carries candidate_test, the
    worker command and the landing mode (gds6-4e7m CONTRACT v1) is recorded as
    is, so the import's Fleet proposal finds every value it shows and checks."""
    from claude_launcher import fleet_preflight, milestone
    doc = milestone_spec()
    doc["planner"].update(candidate_test="npm test", command="/opt/gds6-worker",
                          landing="pr")
    fb = Board()
    wi.execute(doc, fb)
    epic = by_ref(fb)["spec:shelter-m1:milestone"]
    rec = wi.recorded_planner(epic["description"])
    assert (rec["candidate_test"], rec["command"], rec["landing"]) == (
        "npm test", "/opt/gds6-worker", "pr")
    shown = {r["key"]: r["value"] for r in fleet_preflight.summary_of(rec)}
    assert shown["candidate_test"] == "npm test" and shown["landing"] == "pr"
    assert shown["build_command"] == ""  # gds6 does not write it: build not run
    assert milestone.landing_mode(_NoComments(), "E", rec)["mode"] == "pr"
    # An epic imported before the landing key existed reads as local.
    del rec["landing"]
    shown = {r["key"]: r["value"] for r in fleet_preflight.summary_of(rec)}
    assert shown["landing"].startswith("local")


class _NoComments:
    def show(self, iid):
        return {"comments": []}


def test_human_check_is_a_chore_labelled_human_and_never_assigned():
    fb = Board()
    wi.execute(milestone_spec(), fb)
    check = by_ref(fb)["spec:shelter-m1:check"]
    assert check["type"] == "chore"
    assert "human" in check["labels"]
    assert check["assignee"] is None
    assert not [c for c in fb.calls if c[0] == "assign"]
    f1, f2 = (by_ref(fb)[f"spec:shelter-m1:{k}"]["id"] for k in ("F1", "F2"))
    assert sorted(check["deps"]) == sorted([f1, f2])


# ① the same spec twice: nothing new
def test_reimporting_the_same_spec_writes_nothing():
    fb = Board()
    wi.execute(milestone_spec(), fb)
    before = len(fb.writes())
    log = wi.execute(milestone_spec(), fb)
    assert len(fb.writes()) == before
    assert len(fb.issues) == 4
    assert {r["result"] for r in log if r["do"] == "issue"} == {wi.EXISTS}


# ② a fingerprint changed under the same key: refused, zero writes
def test_a_changed_fingerprint_is_refused_before_any_write():
    fb = Board()
    wi.execute(milestone_spec(), fb)
    before = list(fb.calls)
    doc = milestone_spec()
    doc["issues"][2]["fingerprint"] = "rules:c,d@v2"
    add_scope(doc, "F3", "x", at=len(doc["issues"]))
    with pytest.raises(wi.SpecRefused) as exc:
        wi.execute(doc, fb)
    assert "issues.F2.fingerprint" in str(exc.value)
    assert fb.calls == before  # not even the new F3


# the planner block changed: refused, zero writes
def test_a_changed_planner_is_refused_before_any_write():
    fb = Board()
    wi.execute(milestone_spec(), fb)
    before = list(fb.calls)
    doc = milestone_spec()
    doc["planner"]["integration_branch"] = "milestone/other"
    with pytest.raises(wi.SpecRefused) as exc:
        wi.execute(doc, fb)
    assert str(exc.value).count("planner:") == 1
    assert fb.calls == before


def test_a_new_key_is_added_and_the_rest_reused():
    fb = Board()
    wi.execute(milestone_spec(), fb)
    doc = milestone_spec()
    add_scope(doc, "F3", "r:e")
    log = wi.execute(doc, fb)
    created = [r["what"] for r in log if r["result"] == wi.CREATED]
    assert created == ["F3"]


# a dependency added: only that edge is written
def test_an_added_dependency_is_the_only_write():
    fb = Board()
    doc = milestone_spec()
    add_scope(doc, "F3", "r:e")
    wi.execute(doc, fb)
    before = len(fb.calls)
    doc = copy.deepcopy(doc)
    doc["issues"][3]["blocked_by"] = ["F2"]
    wi.execute(doc, fb)
    new = fb.calls[before:]
    f2, f3 = (by_ref(fb)[f"spec:shelter-m1:{k}"]["id"] for k in ("F2", "F3"))
    assert new == [("add_dep", f3, f2)]


def test_a_dropped_dependency_is_kept_and_reported():
    fb = Board()
    wi.execute(milestone_spec(), fb)
    doc = milestone_spec()
    doc["issues"][2]["blocked_by"] = []
    before = len(fb.calls)
    log = wi.execute(doc, fb)
    assert fb.calls[before:] == []
    kept = [r for r in log if r["result"] == wi.KEPT]
    assert [(r["what"], "F1" in r["detail"]) for r in kept] == [("F2", True)]
    f1 = by_ref(fb)["spec:shelter-m1:F1"]["id"]
    assert by_ref(fb)["spec:shelter-m1:F2"]["deps"] == [f1]


def test_a_dependency_that_closes_a_cycle_with_the_board_is_refused():
    fb = Board()
    wi.execute(milestone_spec(), fb)
    before = list(fb.calls)
    doc = milestone_spec()
    doc["issues"][2]["blocked_by"] = []        # F2 no longer lists F1 ...
    doc["issues"][1]["blocked_by"] = ["F2"]    # ... and F1 now waits on F2
    assert workspec.validate(doc) == []        # the spec alone is acyclic
    with pytest.raises(wi.SpecRefused) as exc:
        wi.execute(doc, fb)
    assert "cycle with the board" in str(exc.value)
    assert fb.calls == before


def test_a_new_open_blocker_on_started_work_is_held_for_reconciling():
    fb = Board()
    wi.execute(milestone_spec(), fb)
    f2 = by_ref(fb)["spec:shelter-m1:F2"]
    f2["status"], f2["assignee"] = "in_progress", "s-worker"
    doc = milestone_spec()
    add_scope(doc, "F0", "r:z")
    doc["issues"][2]["blocked_by"] = ["F1", "F0"]
    log = wi.execute(doc, fb)
    f0 = by_ref(fb)["spec:shelter-m1:F0"]["id"]
    assert f0 not in f2["deps"]
    assert [r["result"] for r in log if r["do"] == "dep"
            and r["what"] == "F2"].count(wi.RECONCILE) == 1
    assert any(c.startswith(wi.RECONCILE_MARK) for c in f2["comments"])
    # a rerun neither writes the edge nor repeats the comment
    wi.execute(doc, fb)
    assert sum(c.startswith(wi.RECONCILE_MARK) for c in f2["comments"]) == 1
    assert f0 not in f2["deps"]


def test_a_new_blocker_on_closed_work_is_only_warned():
    fb = Board()
    wi.execute(milestone_spec(), fb)
    f1 = by_ref(fb)["spec:shelter-m1:F1"]
    f1["status"] = "closed"
    doc = milestone_spec()
    add_scope(doc, "F0", "r:z")
    doc["issues"][1]["blocked_by"] = ["F0"]
    before = len(fb.calls)
    log = wi.execute(doc, fb)
    written = fb.calls[before:]
    check = by_ref(fb)["spec:shelter-m1:check"]["id"]
    f0 = by_ref(fb)["spec:shelter-m1:F0"]["id"]
    # F0, and the open human check's edge to it -- nothing on closed F1
    assert [c[0] for c in written] == ["create_issue", "add_dep"]
    assert written[1] == ("add_dep", check, f0)
    assert [r["result"] for r in log if r["do"] == "dep"
            and r["what"] == "F1"] == [wi.WARNED]


def test_a_new_closed_blocker_is_written_as_usual():
    fb = Board()
    wi.execute(milestone_spec(), fb)
    f1 = by_ref(fb)["spec:shelter-m1:F1"]
    f2 = by_ref(fb)["spec:shelter-m1:F2"]
    f1["status"] = "closed"
    f2["status"] = "in_progress"
    f2["deps"] = []                       # the board lost the edge
    log = wi.execute(milestone_spec(), fb)
    assert f2["deps"] == [f1["id"]]
    assert not [r for r in log if r["result"] == wi.RECONCILE]


# --------------------------------------------------------------------------- #
# a parent that does not resolve
# --------------------------------------------------------------------------- #

def nested_epics() -> dict:
    return {"spec": 1, "name": "nest", "workspace": "w",
            "leader": {"mode": "none"},
            "issues": [
                {"key": "sub", "type": "epic", "title": "child epic",
                 "parent": "top"},
                {"key": "top", "type": "epic", "title": "parent epic"},
                {"key": "t", "title": "task", "parent": "sub"},
            ]}


def test_an_epic_listed_before_its_parent_epic_gets_its_parent():
    # Reproduces the orphan: with the old "epics first" stable sort the
    # child epic was created before its parent and written with parent None.
    fb = Board()
    wi.execute(nested_epics(), fb)
    refs = by_ref(fb)
    assert refs["spec:nest:sub"]["parent"] == refs["spec:nest:top"]["id"]
    assert refs["spec:nest:t"]["parent"] == refs["spec:nest:sub"]["id"]


def test_an_unresolved_parent_is_refused_and_creates_nothing():
    fb = Board()
    doc = nested_epics()
    acts = workspec.plan(doc)
    # Put the child first, as the old order did.
    acts.sort(key=lambda a: a.get("key") != "sub")
    imp = wi.Importer(doc, fb)
    with pytest.raises(wi.SpecRefused) as exc:
        imp.run(acts)
    assert "issues.sub.parent" in str(exc.value)
    assert fb.issues == {} and fb.calls == []


def test_the_executor_never_creates_an_orphan_even_unchecked():
    fb = Board()
    doc = nested_epics()
    acts = [a for a in workspec.plan(doc) if a.get("key") == "sub"]
    imp = wi.Importer(doc, fb)
    with pytest.raises(wi.SpecImportError):
        imp._do_issue(acts[0])
    assert fb.issues == {}


def test_a_parent_cycle_is_a_validation_error():
    doc = nested_epics()
    doc["issues"][1]["parent"] = "sub"
    assert any(e.startswith("issues: parent cycle")
               for e in workspec.validate(doc))


# --------------------------------------------------------------------------- #
# the shape of a milestone spec's issues (uegb4.2 first commit: review notes)
# --------------------------------------------------------------------------- #

def test_a_scope_without_a_fingerprint_is_refused():
    doc = milestone_spec()
    del doc["issues"][1]["fingerprint"]
    assert ("issues.F1.fingerprint: a scope of a milestone spec carries its "
            "fingerprint") in workspec.validate(doc)


@pytest.mark.parametrize("kind", ["bug", "doc", "feature"])
def test_a_scope_is_a_task(kind):
    doc = milestone_spec()
    doc["issues"][1]["type"] = kind
    assert any(e.startswith("issues.F1.type: a milestone spec holds scopes")
               for e in workspec.validate(doc))


def test_the_human_check_waits_for_every_scope():
    doc = milestone_spec()
    doc["issues"][3]["blocked_by"] = ["F1"]
    assert ("issues.check.blocked_by: the human check waits for every "
            "scope; missing F2") in workspec.validate(doc)


def test_a_chore_of_a_milestone_spec_is_the_humans():
    doc = milestone_spec()
    doc["issues"][3]["assignee"] = None
    assert any(e.startswith("issues.check.assignee:")
               for e in workspec.validate(doc))


def test_a_milestone_spec_holds_at_most_one_human_check():
    doc = milestone_spec()
    doc["issues"].append({"key": "check2", "type": "chore", "title": "again",
                          "parent": "milestone", "assignee": "human",
                          "blocked_by": ["F1", "F2"]})
    assert any(e.startswith("issues: a milestone spec holds at most one")
               for e in workspec.validate(doc))


def test_a_partial_milestone_spec_needs_no_human_check():
    doc = milestone_spec()
    doc["issues"] = doc["issues"][:2]   # the epic and one scope
    assert workspec.validate(doc) == []


def test_an_adopted_line_needs_no_fingerprint():
    doc = milestone_spec()
    doc["issues"].insert(1, {"key": "prev", "title": "M0 scope", "beads": "claunch-abc"})
    doc["issues"][2]["blocked_by"] = ["prev"]
    assert workspec.validate(doc) == []


@pytest.mark.parametrize("key", ["max_tokens", "tokens_per_run", "maxTokens"])
def test_a_token_count_is_not_a_credential(key):
    doc = milestone_spec()
    doc["planner"][key] = 4096
    assert workspec.validate(doc) == []


def test_the_documented_credential_names_are_the_codes():
    """docs/work-spec.md lists the refused key segments; the list and the
    code's set are the same, so neither drifts from the other."""
    import pathlib
    import re as _re
    text = (pathlib.Path(__file__).resolve().parents[1]
            / "docs" / "work-spec.md").read_text(encoding="utf-8")
    para = text[text.index("**인증 정보는 받지 않는다**"):]
    para = para[:para.index("워커는 인증 정보를")]
    head, _, pairs = para.partition("연이은 두 마디가")
    singles = set(_re.findall(r"`([a-z]+)`", head.split("마디(")[1]))
    singles -= {"tokens"}
    named_pairs = set(_re.findall(r"`([a-z]+_[a-z]+)`", pairs.split("이면")[0]))
    assert singles == workspec._CREDENTIAL_SEGMENTS
    assert {tuple(p.split("_")) for p in named_pairs} == workspec._CREDENTIAL_PAIRS
