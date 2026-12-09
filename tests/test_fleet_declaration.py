"""A Fleet preset's own declaration (claunch-85vet): ``inputs``,
``preflight``, ``status`` and ``actions`` beside the tree; the candidates and
checks ``fleet_preflight`` answers on a board; the daemon routes that serve
them; and the launch record.

The milestone preset is the first declaration: its ``epic`` is picked from
the milestone epics on the chosen workspace's board and reaches the run as
its start input ``spec`` (``as: spec``). The candidate test is the epic's
planner value, shown and never a form field (claunch-dwwyx), and five checks
stand between the form and the import.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat

import pytest
import yaml
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import fleet, fleet_preflight, workspaces
from claude_launcher.daemon import fleet_api, fleet_launches
from test_workspec_import import FakeBackend

MILESTONE = fleet.load(fleet.BUILTIN[fleet.MILESTONE_NAME])
DEFAULT = fleet.load(fleet.BUILTIN[fleet.DEFAULT_NAME])


def _exe(path) -> str:
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def _body(planner: dict) -> str:
    return ("## 목표\nm\n\n## 계획 도구 연결\n```yaml\n"
            + yaml.safe_dump(planner, allow_unicode=True) + "```\n")


class Board:
    """The board calls fleet_preflight and milestone make, over a dict of
    issues: ``list --type epic``, ``list --label``, ``show``."""

    def __init__(self, issues=()):
        self.issues = {i["id"]: i for i in issues}

    def run(self, args):
        assert args[:3] == ["list", "--type", "epic"], args
        return [i for i in self.issues.values() if i.get("issue_type") == "epic"]

    def list_label(self, label):
        return [i for i in self.issues.values() if label in i.get("labels", [])]

    def show(self, iid):
        return self.issues[iid]


def _epic(name, planner, iid="e1", status="open", title="M1"):
    return {"id": iid, "issue_type": "epic", "status": status, "title": title,
            "labels": [f"spec:{name}"], "external_ref": f"spec:{name}:milestone",
            "description": _body(planner)}


@pytest.fixture(autouse=True)
def _milestone_ready(monkeypatch):
    """The ``scopes`` check reads ``milestone.state``; these fixture boards
    carry an epic only, so the milestone answers one ready scope unless a
    test says otherwise (claunch-rlta1)."""
    monkeypatch.setattr(fleet_preflight.milestone, "state",
                        lambda board, spec, **kw: {"ready": ["s1"], "clerk_wait": [],
                                                   "clerk": {"reason_counts": {}}})


def _planner(tmp_path, **over):
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    tool = _exe(tmp_path / "gds6-worker")
    test = _exe(tmp_path / "repo-test")
    p = {"format": 1, "kind": "gds6", "server": "http://planner.test", "workspace": "w",
         "project": "p", "milestone": "M1", "repo": str(repo), "base_branch": "main",
         "integration_branch": "m1", "command": f"{tool} design",
         "candidate_test": f"{test} -q", "excluded_globs": "none"}
    p.update(over)
    return p


def _ok_http(url):
    return True, f"HTTP 200 {url}"


def _ok_planner(planner):
    return True, f"HTTP 200 JSON {planner['server']}"


def _planner_up_but(down):
    """A ``planner`` probe that fails for the server ``down`` alone."""
    return lambda p: (p["server"] != down, p["server"])


# ------------------------------------------------------------- the format


def test_the_builtin_presets_carry_a_valid_declaration():
    assert fleet.validate(MILESTONE) == []
    assert fleet.validate(DEFAULT) == []
    assert [i["name"] for i in fleet.declared_inputs(MILESTONE)] == ["epic"]
    assert fleet.run_input(fleet.declared_inputs(MILESTONE)[0]) == "spec"
    # claunch-2qae0: no planner.repo row (the repository is the workspace's
    # directory), and the candidate test is a warning that does not block.
    # claunch-rlta1 adds the scopes and excluded-globs warnings.
    assert [c["id"] for c in MILESTONE["preflight"]] == [
        "epic", "planner-server", "candidate-test", "scopes", "excluded-globs"]
    sev = {c["id"]: c.get("severity") for c in MILESTONE["preflight"]}
    assert sev["scopes"] == sev["excluded-globs"] == "warning"
    assert {c["id"]: c.get("severity") for c in MILESTONE["preflight"]}["candidate-test"] == "warning"
    assert "task_input" not in MILESTONE["root"]


def test_a_bad_declaration_is_refused_entry_by_entry():
    doc = {**DEFAULT,
           "inputs": [{"name": "x", "kind": "choice"},
                      {"name": "x"},
                      {"name": "y", "candidates": "nowhere", "default": {"from": "planner"}}],
           "preflight": [{"id": "a", "check": "shell", "value": "rm -rf /"},
                         {"id": "b", "check": "epic", "input": "nope"},
                         {"id": "c", "check": "which"},
                         {"id": "d", "check": "path", "value": "{inputs.zz}"}],
           "status": [{"id": "s"}], "actions": "go"}
    text = "\n".join(fleet.validate(doc))
    assert "inputs[0].candidates: a choice input names" in text
    assert "inputs[1].name: duplicate input 'x'" in text
    assert "inputs[2].candidates: one of milestone-epics" in text
    assert "inputs[2].default" in text
    assert "preflight[0].check: one of epic, which, http, path, candidate-test, planner" in text
    assert "not a command" in text
    assert "preflight[1].input" in text
    assert "preflight[2].value: required" in text
    assert "{inputs.zz} names no declared input" in text
    assert "status[0].run" in text
    assert "actions: must be a list" in text


def test_status_and_actions_are_a_checked_format():
    # run names a built-in kind (claunch-n5fvj): a status view the daemon
    # draws, an action on the root run's task or choice -- never a command.
    doc = {**DEFAULT, "inputs": MILESTONE["inputs"],
           "status": [{"id": "s", "label": "현황", "run": "milestone"}],
           "actions": [{"id": "a", "label": "깨우기", "run": "report woke"}]}
    assert fleet.validate(doc) == []
    doc = {**doc, "status": [{"id": "s", "label": "현황", "run": "x --json"}],
           "actions": [{"id": "a", "label": "추가", "run": "y"}]}
    errs = fleet.validate(doc)
    assert any(e.startswith("status[0].run") for e in errs)
    assert any(e.startswith("actions[0].run") for e in errs)


def test_the_declared_inputs_are_launch_inputs_and_free_the_task():
    rows = {r["key"]: r for r in fleet.launch_inputs(MILESTONE)}
    assert rows["inputs.epic"]["kind"] == "choice"
    assert rows["inputs.epic"]["candidates"] == "milestone-epics"
    assert "inputs.candidate_test" not in rows
    assert rows["task"]["required"] is False
    assert next(r for r in fleet.launch_inputs(DEFAULT) if r["key"] == "task")["required"] is True


def test_an_empty_required_input_is_refused():
    errs = fleet.check_launch(MILESTONE, {"workspace": "w", "inputs": {"epic": " "}})
    assert errs == ["inputs.epic: 마일스톤 에픽 is required"]
    errs = fleet.check_launch(MILESTONE, {"inputs": {"ghost": "1"}})
    assert "inputs.ghost: the preset declares no such input" in errs
    assert fleet.check_launch(MILESTONE, {"inputs": {"epic": "m"}}) == []


def test_a_candidate_test_given_to_the_launch_is_refused():
    """claunch-dwwyx: no one-off Fleet override. A launch (or proposal) that
    carries a test command is refused; the command is the epic's."""
    errs = fleet.check_launch(MILESTONE, {"inputs": {"epic": "m", "candidate_test": "t"}})
    assert errs == ["inputs.candidate_test: the preset declares no such input"]


def test_a_value_under_the_run_input_name_is_read_as_the_epic():
    """Records and proposals made before the rename carry ``inputs.spec``;
    ``as: spec`` reads them as ``epic``. A value under both names keeps the
    declared one."""
    out = fleet.normalize_inputs(MILESTONE, {"workspace": "w", "inputs": {"spec": "a"}})
    assert out == {"workspace": "w", "inputs": {"epic": "a"}}
    out = fleet.normalize_inputs(MILESTONE, {"inputs": {"spec": "a", "epic": "b"}})
    assert out["inputs"]["epic"] == "b"
    assert fleet.check_launch(MILESTONE, {"inputs": {"spec": "a"}}) == []
    root = fleet.expand(MILESTONE, {"default_profile": "sr", "inputs": {"spec": "a"}})["spec"]["agents"][0]
    assert root["inputs"] == {"spec": "a"}


def test_every_declared_input_is_a_start_input_of_the_root():
    """Each declared input reaches the run, under its ``as`` name: the epic
    input is the scheduler's ``spec``."""
    out = fleet.expand(MILESTONE, {"default_profile": "sr", "inputs": {"epic": "sz-M1"}})
    root = out["spec"]["agents"][0]
    assert root["inputs"] == {"spec": "sz-M1"}
    assert root["task"].splitlines()[0].endswith("sz-M1")
    assert "candidate_test" not in root["task"] and "시험 명령:" not in root["task"]


# ------------------------------------------------------- candidates, checks


def test_the_candidates_are_the_boards_open_milestone_epics(tmp_path):
    board = Board([_epic("sz-M1", _planner(tmp_path, candidate_test="make t")),
                   _epic("sz-M2", _planner(tmp_path), iid="e2"),
                   _epic("old", _planner(tmp_path), iid="e3", status="closed"),
                   {"id": "x", "issue_type": "epic", "external_ref": "spec:a:root"}])
    got = fleet_preflight.candidates(MILESTONE, board)["epic"]
    assert got["error"] == ""
    assert [c["value"] for c in got["candidates"]] == ["sz-M1", "sz-M2"]
    # nothing fills a form field; the epic's values are shown beside the pick
    assert got["candidates"][0]["defaults"] == {}
    shown = {r["key"]: r["value"] for r in got["candidates"][0]["summary"]}
    assert shown["candidate_test"] == "make t"
    assert shown["base_branch"] == "main" and shown["integration_branch"] == "m1"
    assert list(shown) == [k for k, _ in fleet.PLANNER_SHOWN]


def test_a_value_the_epic_does_not_record_is_shown_as_missing(tmp_path):
    planner = _planner(tmp_path)
    del planner["candidate_test"]
    got = fleet_preflight.candidates(MILESTONE, Board([_epic("sz-M1", planner)]))["epic"]
    shown = {r["key"]: r["value"] for r in got["candidates"][0]["summary"]}
    assert shown["candidate_test"] == ""



def test_the_planners_scope_and_rule_counts_are_shown(tmp_path):
    # claunch-ih80s: gds6 writes planner.scope_count / planner.rule_count as
    # YAML integers; a string it carried over from an epic body is shown as is.
    planner = _planner(tmp_path, scope_count=4, rule_count="17")
    got = fleet_preflight.candidates(MILESTONE, Board([_epic("sz-M1", planner)]))["epic"]
    rows = {r["key"]: r for r in got["candidates"][0]["summary"]}
    assert (rows["scope_count"]["label"], rows["scope_count"]["value"]) == ("범위 수", "4")
    assert (rows["rule_count"]["label"], rows["rule_count"]["value"]) == ("구현할 규칙 수", "17")


def test_an_epic_without_the_counts_shows_them_missing_and_zero_is_zero(tmp_path):
    # An epic imported before the keys existed records neither: missing, not 0.
    got = fleet_preflight.candidates(MILESTONE, Board([_epic("sz-M1", _planner(tmp_path))]))["epic"]
    shown = {r["key"]: r["value"] for r in got["candidates"][0]["summary"]}
    assert (shown["scope_count"], shown["rule_count"]) == ("", "")
    # A milestone of no scope counts 0, and 0 is a value.
    shown = {r["key"]: r["value"] for r in fleet_preflight.summary_of(
        _planner(tmp_path, scope_count=0, rule_count=0))}
    assert (shown["scope_count"], shown["rule_count"]) == ("0", "0")

def _launch(spec="sz-M1"):
    return {"inputs": {"epic": spec}}


def test_every_check_passes_on_a_ready_milestone(tmp_path):
    board = Board([_epic("sz-M1", _planner(tmp_path))])
    rows = fleet_preflight.preflight(MILESTONE, _launch(), board, http=_ok_http, planner_check=_ok_planner)
    assert [(r["id"], r["ok"]) for r in rows] == [
        ("epic", True), ("planner-server", True), ("candidate-test", True), ("scopes", True),
        ("excluded-globs", True)], rows


def test_zero_ready_scopes_is_a_warning_with_the_clerk_waits_by_reason(tmp_path, monkeypatch):
    from claude_launcher import milestone
    monkeypatch.setattr(fleet_preflight.milestone, "state", lambda board, spec, **kw: {
        "ready": [], "clerk_wait": ["s1", "s2", "s3"], "decision": ["s4"],
        "clerk": {"reason_counts": {milestone.CLERK_REASON_SERVER: 2,
                                    milestone.CLERK_REASON_DESIGN: 1}}})
    rows = {r["id"]: r for r in fleet_preflight.preflight(
        MILESTONE, _launch(), Board([_epic("sz-M1", _planner(tmp_path))]),
        http=_ok_http, planner_check=_ok_planner)}
    row = rows["scopes"]
    assert row["ok"] is False and row["severity"] == "warning"
    assert "ready 0 · 서기 확인 대기 3(서버 막힘 2, 설계 단계에서 멈춤 1)" in row["detail"]
    assert "결정 대기 1" in row["detail"] and "지금 배정할 범위가 없다" in row["detail"]
    assert fleet_preflight.blocking(list(rows.values())) == []


def test_a_board_the_scopes_check_cannot_read_fails_the_warning_only(tmp_path, monkeypatch):
    def broken(board, spec, **kw):
        raise RuntimeError("bd exited 1")
    monkeypatch.setattr(fleet_preflight.milestone, "state", broken)
    rows = {r["id"]: r for r in fleet_preflight.preflight(
        MILESTONE, _launch(), Board([_epic("sz-M1", _planner(tmp_path))]),
        http=_ok_http, planner_check=_ok_planner)}
    assert rows["scopes"]["ok"] is False and "bd exited 1" in rows["scopes"]["detail"]


def test_an_epic_without_excluded_globs_says_how_to_record_them(tmp_path):
    planner = _planner(tmp_path)
    del planner["excluded_globs"]
    rows = {r["id"]: r for r in fleet_preflight.preflight(
        MILESTONE, _launch(), Board([_epic("sz-M1", planner)]),
        http=_ok_http, planner_check=_ok_planner)}
    row = rows["excluded-globs"]
    assert row["ok"] is False and row["severity"] == "warning"
    assert "milestone outside 가 unknown 으로 멈춘다" in row["detail"]
    assert ("claunch milestone planner --spec sz-M1 --set excluded_globs=<globs|none> "
            "--by <사람>") in row["detail"]
    assert fleet_preflight.blocking(list(rows.values())) == []


def test_recorded_excluded_globs_pass_and_are_shown(tmp_path):
    rows = {r["id"]: r for r in fleet_preflight.preflight(
        MILESTONE, _launch(), Board([_epic("sz-M1", _planner(tmp_path, excluded_globs="docs/**"))]),
        http=_ok_http, planner_check=_ok_planner)}
    assert rows["excluded-globs"]["ok"] is True
    assert "docs/**" in rows["excluded-globs"]["detail"]


def test_a_missing_epic_fails_the_epic_check_and_what_needs_its_planner(tmp_path):
    rows = {r["id"]: r for r in fleet_preflight.preflight(
        MILESTONE, _launch(spec="nope"), Board([]), http=_ok_http, planner_check=_ok_planner)}
    assert rows["epic"]["ok"] is False and "no milestone epic" in rows["epic"]["detail"]
    assert rows["planner-server"]["ok"] is False
    assert "no value for planner." in rows["planner-server"]["detail"]
    assert rows["candidate-test"]["ok"] is False
    assert "no milestone epic" in rows["candidate-test"]["detail"]


def _repo_with(tmp_path, pool=None, branch="m1", name="repo"):
    """The planner's repo as a git repo whose ``branch`` holds ``pool`` as .claunch/pool.yaml.

    ``name`` picks the folder, so a test that needs a second repository makes one
    beside the first instead of deleting it (git's read-only objects make a delete fail on Windows).
    """
    import subprocess

    repo = tmp_path / name
    repo.mkdir(exist_ok=True)
    run = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                    check=True, capture_output=True)
    run("init", "-q", "-b", branch)
    (repo / "f").write_text("f")
    if pool is not None:
        (repo / ".claunch").mkdir()
        (repo / ".claunch" / "pool.yaml").write_text(pool, encoding="utf-8")
    run("add", "-A")
    run("commit", "-q", "-m", "c")
    return repo


def _candidate_row(tmp_path, **over):
    planner = _planner(tmp_path, **over)
    planner = {k: v for k, v in planner.items() if v is not None}
    rows = {r["id"]: r for r in fleet_preflight.preflight(
        MILESTONE, _launch(), Board([_epic("sz-M1", planner)]), http=_ok_http, planner_check=_ok_planner)}
    return rows["candidate-test"]


def test_without_an_epic_value_or_pool_yaml_the_failure_names_both_places(tmp_path):
    """claunch-nb3vu: the repository's pool.yaml test is the usual place and is
    named first; the epic's candidate_test is the one-off override."""
    _repo_with(tmp_path)
    row = _candidate_row(tmp_path, candidate_test="")
    detail = row["detail"]
    assert row["ok"] is False and detail.startswith("병합 후보 시험 명령이 없다")
    assert detail.index(".claunch/pool.yaml") < detail.index("candidate_test=")
    assert "claunch milestone planner --spec sz-M1 --set candidate_test=" in detail


def test_a_pool_yaml_test_block_satisfies_the_check_on_any_platform(tmp_path):
    """The host that checks need not be the machine integrate runs on, so a
    command for any one platform (or a default) is enough."""
    for i, step in enumerate(("- windows: Tests\\run.bat", "- default: make t", "- macos: ./t.sh")):
        repo = _repo_with(tmp_path, f"test:\n  steps:\n    {step}\n", name=f"repo{i}")
        row = _candidate_row(tmp_path, repo=str(repo), candidate_test="")
        assert row["ok"] is True, (step, row["detail"])
        assert ".claunch/pool.yaml test: 1 step(s) @ m1" in row["detail"]


def test_a_pool_yaml_without_a_test_block_or_malformed_fails_with_the_reason(tmp_path):
    repo = _repo_with(tmp_path, "setup:\n  steps:\n    - default: x\n")
    row = _candidate_row(tmp_path, repo=str(repo), candidate_test="")
    assert row["ok"] is False and "test 블록이 없다" in row["detail"]
    repo = _repo_with(tmp_path, "test:\n  steps:\n    - solaris: x\n", name="repo2")
    row = _candidate_row(tmp_path, repo=str(repo), candidate_test="")
    assert row["ok"] is False and "test.steps[1]: unknown key(s) solaris" in row["detail"]


def test_the_epics_candidate_test_is_checked_first_and_needs_no_pool_yaml(tmp_path):
    _repo_with(tmp_path)
    assert _candidate_row(tmp_path)["ok"] is True
    row = _candidate_row(tmp_path, candidate_test="no-such-tool-nb3vu -q")
    assert row["ok"] is False and "not found on PATH" in row["detail"]


def test_an_epic_without_a_planner_command_launches(tmp_path):
    """Planner contract v2 (claunch-n73rk): the scope workflow calls the
    planner over HTTP (claunch milestone gds6), so a command missing from
    PATH, or none at all, is not a preflight failure."""
    for planner in (_planner(tmp_path, command="gds6-worker-nowhere design"),
                    {k: v for k, v in _planner(tmp_path).items() if k != "command"}):
        rows = fleet_preflight.preflight(MILESTONE, _launch(), Board([_epic("sz-M1", planner)]),
                                         http=_ok_http, planner_check=_ok_planner)
        assert [(r["id"], r["ok"]) for r in rows] == [
            ("epic", True), ("planner-server", True), ("candidate-test", True), ("scopes", True),
        ("excluded-globs", True)], rows


def test_the_server_and_test_checks_each_fail_on_their_own(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    board = Board([_epic("sz-M1", _planner(tmp_path, candidate_test="./gradlew test"))])
    rows = {r["id"]: r for r in fleet_preflight.preflight(
        MILESTONE, _launch(), board, planner_check=lambda p: (False, f"{p['server']}: refused"), base_dir=str(ws))}
    assert rows["planner-server"] == {**rows["planner-server"], "ok": False,
                                      "detail": "http://planner.test: refused"}
    # ./gradlew is looked for in the workspace's directory, not the planner's repo.
    assert rows["candidate-test"]["ok"] is False
    assert str(ws / "gradlew") in rows["candidate-test"]["detail"]
    # The server row blocks the launch; the candidate-test row is a warning.
    assert [r["id"] for r in fleet_preflight.blocking(list(rows.values()))] == ["planner-server"]


def test_the_repository_is_the_workspace_and_a_recorded_repo_is_not_read(tmp_path):
    """claunch-2qae0: an epic imported with ``repo:`` naming a path on another
    machine (/home/... on D06) launches here: no row checks that path, and the
    candidate test reads .claunch/pool.yaml from the chosen workspace."""
    ws = _repo_with(tmp_path, "test:\n  steps:\n    - windows: Tests\\run.bat ci\n",
                    name="ws")
    planner = _planner(tmp_path, repo="/home/someone/works/elsewhere", candidate_test="")
    rows = fleet_preflight.preflight(MILESTONE, _launch(), Board([_epic("sz-M1", planner)]),
                                     http=_ok_http, planner_check=_ok_planner, base_dir=str(ws))
    assert [(r["id"], r["ok"]) for r in rows] == [
        ("epic", True), ("planner-server", True), ("candidate-test", True), ("scopes", True),
        ("excluded-globs", True)], rows
    assert "/home/someone" not in " ".join(r["detail"] for r in rows)


def test_a_failed_warning_row_does_not_block(tmp_path):
    ws = _repo_with(tmp_path, name="ws")  # no pool.yaml
    planner = _planner(tmp_path, candidate_test="")
    rows = fleet_preflight.preflight(MILESTONE, _launch(), Board([_epic("sz-M1", planner)]),
                                     http=_ok_http, planner_check=_ok_planner, base_dir=str(ws))
    row = {r["id"]: r for r in rows}["candidate-test"]
    assert (row["ok"], row["severity"]) == (False, "warning")
    assert fleet_preflight.blocking(rows) == []


def test_a_severity_is_error_or_warning():
    doc = {**MILESTONE, "preflight": [{"id": "a", "check": "candidate-test", "severity": "fatal"}]}
    assert "preflight[0].severity: one of error, warning" in fleet.validate(doc)


def test_a_relative_test_command_is_found_in_the_planner_repo(tmp_path):
    board = Board([_epic("sz-M1", _planner(tmp_path, candidate_test="./gradlew test"))])
    _exe(tmp_path / "repo" / "gradlew")
    rows = {r["id"]: r for r in fleet_preflight.preflight(
        MILESTONE, _launch(), board, http=_ok_http, planner_check=_ok_planner)}
    assert rows["candidate-test"]["ok"] is True


def test_the_http_probe_counts_any_answer(monkeypatch):
    import urllib.error
    import urllib.request

    def refuse(*_a, **_k):
        raise urllib.error.URLError("refused")
    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    assert fleet_preflight.http_probe("http://x.test") == (False, "http://x.test: refused")

    def unauthorized(*_a, **_k):
        raise urllib.error.HTTPError("http://x.test", 401, "no", {}, None)
    monkeypatch.setattr(urllib.request, "urlopen", unauthorized)
    assert fleet_preflight.http_probe("http://x.test") == (True, "HTTP 401")


# ------------------------------------------------------------- the routes


def _run(scenario, board, made=None, http=_ok_http, planner=_ok_planner):
    def make(doc, board_dir, *, app, loop, actor):
        fake = FakeBackend()
        if made is not None:
            made.append(fake)
        return fake

    async def go():
        app = web.Application()
        fleet_api.install(app, backend=make, board=lambda _d: board, http_probe=http,
                          planner_probe=planner)
        async with TestClient(TestServer(app)) as client:
            async def call(method, path, body=None, status=200):
                r = await client.request(method, "/api/fleet/" + path, json=body)
                assert r.status == status, await r.text()
                return await r.json()
            await scenario(call)
    asyncio.run(go())


def _workspace(tmp_path, name="ws"):
    d = tmp_path / name
    d.mkdir()
    return workspaces.add(str(d), name=name).path


def test_the_inputs_route_lists_candidates_without_the_planner(home, tmp_path):
    _workspace(tmp_path)
    board = Board([_epic("sz-M1", _planner(tmp_path, candidate_test="make t"))])

    async def scenario(call):
        out = await call("POST", "inputs", {"preset": "milestone", "workspace": "ws"})
        epic = next(r for r in out["inputs"] if r["input"] == "epic")
        assert [c["value"] for c in epic["choices"]] == ["sz-M1"]
        shown = {r["key"]: r["value"] for r in epic["choices"][0]["summary"]}
        assert shown["candidate_test"] == "make t"
        assert "planner" not in epic["choices"][0]
        out = await call("POST", "inputs", {"preset": "milestone", "workspace": ""})
        assert out["board_error"] and next(r for r in out["inputs"] if r["input"] == "epic")["choices"] == []
        presets = (await call("GET", "presets"))["presets"]
        ms = next(p for p in presets if p["name"] == "milestone")
        assert [c["id"] for c in ms["preflight"]][0] == "epic"
    _run(scenario, board)


def test_a_launch_with_a_red_check_is_refused_and_recorded(home, tmp_path):
    _workspace(tmp_path)
    board = Board([])
    made = []

    async def scenario(call):
        body = {"preset": "milestone", "launch": {"workspace": "ws", "default_profile": "sr",
                                                  **_launch(spec="nope")}}
        out = await call("POST", "preflight", body)
        assert out["ok"] is False and out["checks"][0]["id"] == "epic"
        out = await call("POST", "launch", body, 400)
        assert out["preflight_error"] is True and "no milestone epic" in out["error"]
        rec = (await call("GET", "launches"))["launches"][0]
        assert (rec["ok"], rec["preset"], rec["sessions"]) == (False, "milestone", [])
        assert rec["inputs"] == {"epic": "nope"}
    _run(scenario, board, made)
    assert made == []


def test_a_launch_that_runs_is_recorded_with_its_sessions(home, tmp_path):
    ws = _workspace(tmp_path)
    board = Board([_epic("sz-M1", _planner(tmp_path))])

    async def scenario(call):
        body = {"preset": "milestone", "launch": {
            "workspace": "ws", "default_profile": "sr", "name": "fleet-ms",
            "params": {"workers": 1}, **_launch()}}
        out = await call("POST", "launch", body)
        assert out["ok"] is True
        rec = (await call("GET", "launches"))["launches"][0]
        assert rec["ok"] is True and rec["spec"] == "fleet-ms"
        assert rec["workspace"] == "ws" and rec["board"] == ws
        assert rec["sessions"] and rec["mesh"] == out["mesh"]
        # planner-command row gone (claunch-n73rk), planner-repo row gone (claunch-2qae0)
        assert [c["ok"] for c in rec["preflight"]] == [True] * 5
    _run(scenario, board)
    lines = fleet_launches.path().read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["preset"] == "milestone"


def test_a_preset_without_checks_launches_as_before_and_is_recorded(home, tmp_path):
    _workspace(tmp_path)

    async def scenario(call):
        out = await call("POST", "launch", {"preset": fleet.DEFAULT_NAME, "launch": {
            "task": "t", "workspace": "ws", "default_profile": "sr", "name": "fleet-d",
            "params": {"leads": 1, "workers": 0}}})
        assert out["ok"] is True
        rec = (await call("GET", "launches"))["launches"][0]
        assert rec["preset"] == fleet.DEFAULT_NAME and "preflight" not in rec
    _run(scenario, Board([]))


# ------------------------------------------------- a proposal (claunch-ijzb9)


def test_a_choice_given_its_epic_id_resolves_to_the_spec_name(tmp_path):
    board = Board([_epic("sz-shelter-zero-r2", _planner(tmp_path), iid="sz-371")])
    launch, resolved, errs = fleet_preflight.resolve_choices(
        MILESTONE, {"workspace": "ws", **_launch(spec="sz-371")}, board)
    assert errs == []
    assert launch["inputs"]["epic"] == "sz-shelter-zero-r2"
    assert resolved == [{"input": "epic", "given": "sz-371", "value": "sz-shelter-zero-r2"}]
    # the spec name itself stands, with nothing to report
    launch, resolved, errs = fleet_preflight.resolve_choices(
        MILESTONE, _launch(spec="sz-shelter-zero-r2"), board)
    assert (launch["inputs"]["epic"], resolved, errs) == ("sz-shelter-zero-r2", [], [])


def test_a_choice_that_is_no_candidate_is_refused_with_the_candidates(tmp_path):
    board = Board([_epic("sz-M1", _planner(tmp_path), iid="e7")])
    _launch_, resolved, errs = fleet_preflight.resolve_choices(
        MILESTONE, _launch(spec="sz-999"), board)
    assert resolved == [] and len(errs) == 1
    assert errs[0].startswith("inputs.epic: 'sz-999' is not a candidate")
    assert "sz-M1 (e7)" in errs[0]


def _propose(spec):
    return {"session": "s1", "preset": "milestone", "reason": "why",
            "launch": {"workspace": "ws", "default_profile": "sr", **_launch(spec)}}


def test_a_proposal_given_an_epic_id_is_stored_with_the_spec_name(home, tmp_path):
    _workspace(tmp_path)
    board = Board([_epic("sz-shelter-zero-r2", _planner(tmp_path), iid="sz-371")])

    async def scenario(call):
        out = await call("POST", "proposals", _propose("sz-371"))
        assert out["resolved"] == [{"input": "epic", "given": "sz-371",
                                    "value": "sz-shelter-zero-r2"}]
        stored = (await call("GET", "proposals"))["proposals"][0]
        assert stored["launch"]["inputs"] == {"epic": "sz-shelter-zero-r2"}
    _run(scenario, board)


def test_a_proposal_that_cannot_start_is_refused_when_it_is_made(home, tmp_path):
    _workspace(tmp_path)
    board = Board([_epic("sz-M1", _planner(tmp_path), iid="e7"),
                   _epic("sz-M2", _planner(tmp_path, server="http://down.test"), iid="e8"),
                   _epic("sz-M3", _planner(tmp_path, candidate_test="./gone/run"), iid="e9")])

    async def scenario(call):
        # not a candidate: refused, the candidates named
        out = await call("POST", "proposals", _propose("sz-999"), 400)
        assert "sz-M1 (e7)" in out["error"] and out["launch_error"] is True
        # a candidate whose preset check fails: refused with the check rows
        out = await call("POST", "proposals", _propose("sz-M2"), 400)
        assert out["preflight_error"] is True
        assert [c["id"] for c in out["preflight"] if not c["ok"]] == ["planner-server"]
        # a required input left empty, and one the preset does not declare
        body = _propose("sz-M1")
        body["launch"]["inputs"] = {"epic": "", "ghost": "x"}
        out = await call("POST", "proposals", body, 400)
        assert "inputs.epic" in out["error"] and "inputs.ghost" in out["error"]
        # no board to read the candidates from
        body = _propose("sz-M1")
        body["launch"]["workspace"] = ""
        out = await call("POST", "proposals", body, 400)
        assert "cannot check the choice inputs" in out["error"]
        assert (await call("GET", "proposals"))["proposals"] == []
        # and a ready one is filed
        assert (await call("POST", "proposals", _propose("sz-M1")))["ok"] is True
        # a failed warning check (the candidate test, claunch-2qae0) does not refuse it
        assert (await call("POST", "proposals", _propose("sz-M3")))["ok"] is True
    _run(scenario, board, planner=_planner_up_but("http://down.test"))
