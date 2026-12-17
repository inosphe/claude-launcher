"""claunch-bw57j.1: the deploy declaration parser, the grader and `claunch deploy plan`."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from claude_launcher import cli, deploy_decl
from claude_launcher.deploy_decl import DeclarationError

REPO_ROOT = Path(__file__).resolve().parents[1]

DECL = """\
version: 1
targets:
  daemon:
    kind: claunch-daemon
    branch: master
    default: restart
    rules:
      - grade: none
        paths: ["tests/**", "docs/**", "*.md"]
      - grade: reload
        paths: ["src/pkg/static/**"]
      - grade: restart
        paths: ["src/**/*.py"]
"""


def target(text: str = DECL) -> deploy_decl.Target:
    return deploy_decl.parse(text).targets["daemon"]


# --------------------------------------------------------------------------- #
# parser
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "text, needle",
    [
        (DECL.replace("version: 1", "version: 2"), "version"),
        (DECL.replace("version: 1", "version: true"), "version"),
        (DECL.replace("version: 1", "version: 1.0"), "version"),
        (DECL.replace("version: 1", "version: '1'"), "version"),
        (DECL + "extra: 1\n", "unknown key"),
        (DECL.replace("branch: master", "branch: master\n    restart: x"), "unknown key"),
        (DECL.replace("kind: claunch-daemon", "kind: command"), "unknown kind"),
        (DECL.replace("grade: reload", "grade: hot"), "unknown grade"),
        (DECL.replace("default: restart", "default: later"), "unknown grade"),
        (DECL.replace('paths: ["src/pkg/static/**"]', "paths: []"), "non-empty list"),
        (DECL.replace('paths: ["src/pkg/static/**"]', 'paths: ["src/pkg/static/"]'), "name files"),
        (DECL.replace('paths: ["src/pkg/static/**"]', 'paths: ["src/a**"]'), "whole segment"),
        (DECL.replace('paths: ["src/pkg/static/**"]', 'paths: ["src/[z-a].js"]'), "not valid"),
        ("- not a mapping\n", "mapping"),
        (": : :\n", "YAML"),
    ],
)
def test_a_declaration_not_fully_understood_is_refused(text, needle):
    with pytest.raises(DeclarationError, match=needle):
        deploy_decl.parse(text)


def test_default_is_restart_when_absent():
    t = target(DECL.replace("    default: restart\n", ""))
    assert t.default == "restart"
    assert t.grade_of("unmatched/file")[0] == "restart"


def test_a_path_takes_the_highest_matching_grade_whatever_the_rule_order():
    forward = target(DECL.replace('"src/**/*.py"', '"src/**"'))
    reordered_text = """\
version: 1
targets:
  daemon:
    kind: claunch-daemon
    rules:
      - grade: restart
        paths: ["src/**"]
      - grade: reload
        paths: ["src/pkg/static/**"]
      - grade: none
        paths: ["tests/**"]
"""
    reordered = target(reordered_text)
    for t in (forward, reordered):
        assert t.grade_of("src/pkg/static/app.js")[0] == "restart"
        assert t.grade_of("tests/test_x.py")[0] == "none"


def test_unmatched_paths_take_the_default():
    t = target(DECL.replace("default: restart", "default: none"))
    assert t.grade_of("misc/thing.txt") == ("none", "default")


@pytest.mark.parametrize(
    "pattern, path, hit",
    [
        ("*.md", "README.md", True),
        ("*.md", "src/pkg/prompt.md", False),
        ("tests/**", "tests/a/b/c.py", True),
        ("tests/**", "tests", False),
        ("src/**/*.py", "src/a.py", True),
        ("src/**/*.py", "src/a/b/c.py", True),
        ("src/**/*.py", "src/a/b/c.pyc", False),
        ("src/*/x.yaml", "src/a/b/x.yaml", False),
        ("a?c", "abc", True),
        ("a?c", "a/c", False),
        ("[ab].txt", "b.txt", True),
        (".beads/**", ".beads/issues.jsonl", True),
        ("docs/**", "docs4users/x.md", False),
    ],
)
def test_patterns_are_segment_anchored(pattern, path, hit):
    assert bool(deploy_decl.compile_pattern(pattern).match(path)) is hit


# --------------------------------------------------------------------------- #
# grading
# --------------------------------------------------------------------------- #
def test_classify_takes_the_highest_grade_and_judges_both_rename_paths():
    t = target()
    plan = deploy_decl.classify(t, [("R", "tests/old.py", "src/pkg/new.py")])
    assert plan.grade == "restart"
    assert [(p.path, p.grade) for p in plan.paths] == [
        ("tests/old.py", "none"), ("src/pkg/new.py", "restart"),
    ]


def test_classify_without_a_target_restarts_everything():
    plan = deploy_decl.classify(None, [("M", "tests/a.py")], refused="why")
    assert plan.grade == "restart" and plan.refused == "why"


def test_no_changes_is_none():
    assert deploy_decl.classify(target(), []).grade == "none"


# --------------------------------------------------------------------------- #
# plan over a git repository
# --------------------------------------------------------------------------- #
def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True,
        text=True, encoding="utf-8",
    ).stdout.strip()


def commit(repo: Path, files: dict, message: str) -> str:
    for rel, body in files.items():
        p = repo / rel
        if body is None:
            git(repo, "rm", "-q", rel)
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
        git(repo, "add", rel)
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "master")
    git(r, "config", "user.email", "t@example.invalid")
    git(r, "config", "user.name", "t")
    git(r, "config", "core.autocrlf", "false")
    commit(r, {
        ".claunch/deploy.yaml": DECL,
        "src/pkg/core.py": "x = 1\n",
        "src/pkg/static/app.js": "1\n",
        "tests/test_a.py": "a\n",
    }, "boot")
    return r


def test_plan_grades_tests_none_src_restart_static_reload(repo):
    boot = git(repo, "rev-parse", "HEAD")
    t1 = commit(repo, {"tests/test_a.py": "b\n"}, "tests")
    assert deploy_decl.plan(repo, base=boot, tip=t1).grade == "none"
    t2 = commit(repo, {"src/pkg/static/app.js": "2\n"}, "static")
    assert deploy_decl.plan(repo, base=t1, tip=t2).grade == "reload"
    t3 = commit(repo, {"src/pkg/core.py": "x = 2\n"}, "src")
    assert deploy_decl.plan(repo, base=t2, tip=t3).grade == "restart"


def test_a_rename_is_parsed_from_git_and_judged_on_both_paths(repo):
    boot = git(repo, "rev-parse", "HEAD")
    git(repo, "mv", "tests/test_a.py", "src/pkg/moved.py")
    git(repo, "commit", "-q", "-m", "rename")
    tip = git(repo, "rev-parse", "HEAD")
    changes = deploy_decl.changed_paths(repo, boot, tip)
    assert changes == [("R", "tests/test_a.py", "src/pkg/moved.py")]
    plan = deploy_decl.plan(repo, base=boot, tip=tip)
    assert plan.grade == "restart"
    assert [(p.path, p.grade, p.status) for p in plan.paths] == [
        ("tests/test_a.py", "none", "R"), ("src/pkg/moved.py", "restart", "R"),
    ]


def test_a_none_merge_followed_by_src_accumulates_from_the_boot_commit(repo):
    boot = git(repo, "rev-parse", "HEAD")
    commit(repo, {"tests/test_a.py": "b\n"}, "tests")
    tip = commit(repo, {"src/pkg/core.py": "x = 2\n"}, "src")
    plan = deploy_decl.plan(repo, base=boot, tip=tip)
    assert plan.grade == "restart"
    assert {p.path for p in plan.paths} == {"tests/test_a.py", "src/pkg/core.py"}


def test_no_declaration_keeps_todays_answer(repo):
    boot = git(repo, "rev-parse", "HEAD")
    tip = commit(repo, {".claunch/deploy.yaml": None, "tests/test_a.py": "c\n"}, "drop")
    plan = deploy_decl.plan(repo, base=boot, tip=tip)
    assert plan.grade == "restart" and "no .claunch/deploy.yaml" in plan.refused


def test_the_declaration_is_read_from_the_tip(repo):
    boot = git(repo, "rev-parse", "HEAD")
    broken = DECL.replace("grade: reload", "grade: hot")
    tip = commit(repo, {".claunch/deploy.yaml": broken, "tests/test_a.py": "c\n"}, "x")
    plan = deploy_decl.plan(repo, base=boot, tip=tip)
    assert plan.grade == "restart" and "unknown grade" in plan.refused
    # The working tree's copy is not consulted.
    (repo / ".claunch/deploy.yaml").write_text(DECL, encoding="utf-8")
    assert deploy_decl.plan(repo, base=boot, tip=tip).refused


def test_an_invalid_pattern_in_the_tip_restarts_everything(repo):
    boot = git(repo, "rev-parse", "HEAD")
    broken = DECL.replace('"src/pkg/static/**"', '"src/[z-a].js"')
    tip = commit(repo, {".claunch/deploy.yaml": broken, "tests/test_a.py": "d\n"}, "x")
    plan = deploy_decl.plan(repo, base=boot, tip=tip)
    assert plan.grade == "restart" and "not valid" in plan.refused


def test_an_unknown_target_restarts_everything(repo):
    boot = git(repo, "rev-parse", "HEAD")
    tip = commit(repo, {"tests/test_a.py": "c\n"}, "x")
    plan = deploy_decl.plan(repo, base=boot, tip=tip, target="web")
    assert plan.grade == "restart" and "no target 'web'" in plan.refused


def test_base_defaults_to_the_daemon_boot_commit(repo, tmp_path):
    boot = git(repo, "rev-parse", "HEAD")
    commit(repo, {"tests/test_a.py": "c\n"}, "x")
    dj = tmp_path / "daemon.json"
    dj.write_text(json.dumps({"started_at": "x", "code": {"head": boot}}), encoding="utf-8")
    plan = deploy_decl.plan(repo, daemon_json=dj)
    assert plan.base == boot and plan.grade == "none"


def test_an_unknown_boot_commit_cannot_be_planned(repo, tmp_path):
    dj = tmp_path / "daemon.json"
    dj.write_text(json.dumps({"code": {}}), encoding="utf-8")
    with pytest.raises(LookupError):
        deploy_decl.plan(repo, daemon_json=dj)
    with pytest.raises(LookupError):
        deploy_decl.plan(repo, base="0" * 40)


# --------------------------------------------------------------------------- #
# claunch deploy plan
# --------------------------------------------------------------------------- #
def test_cli_plan_prints_json(repo, capsys):
    boot = git(repo, "rev-parse", "HEAD")
    tip = commit(repo, {"src/pkg/static/app.js": "9\n"}, "x")
    rc = cli.main(["deploy", "plan", "--repo", str(repo), "--base", boot,
                   "--tip", tip, "--json"])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["grade"] == "reload"
    assert doc["counts"] == {"none": 0, "reload": 1, "restart": 0}
    assert doc["paths"][0]["why"] == "reload: src/pkg/static/**"


def test_cli_plan_without_a_boot_commit_is_exit_2(repo, tmp_path, capsys):
    rc = cli.main(["deploy", "plan", "--repo", str(repo),
                   "--daemon-json", str(tmp_path / "missing.json")])
    assert rc == 2
    assert "cannot tell" in capsys.readouterr().err


def test_cli_plan_with_a_given_declaration(repo, tmp_path, capsys):
    boot = git(repo, "rev-parse", "HEAD")
    tip = commit(repo, {"tests/test_a.py": "z\n"}, "x")
    decl = tmp_path / "d.yaml"
    decl.write_text(DECL.replace('"tests/**", ', ""), encoding="utf-8")
    assert cli.main(["deploy", "plan", "--repo", str(repo), "--base", boot,
                     "--tip", tip, "--decl", str(decl)]) == 0
    out = capsys.readouterr().out
    assert "grade:   restart" in out and f"declared by: {decl}" in out


# --------------------------------------------------------------------------- #
# this repository's declaration
# --------------------------------------------------------------------------- #
def this_repo_target() -> deploy_decl.Target:
    text = (REPO_ROOT / deploy_decl.DECL_PATH).read_text(encoding="utf-8")
    return deploy_decl.parse(text).targets["daemon"]


def tracked() -> list:
    return git(REPO_ROOT, "ls-files").splitlines()


def test_this_repository_declares_the_daemon_target():
    t = this_repo_target()
    assert (t.kind, t.branch, t.default) == ("claunch-daemon", "master", "restart")


#: Top-level entries this repository leaves to ``default: restart`` on purpose
#: (see the comment in .claunch/deploy.yaml). A new entry restarts as well;
#: listing it here, or giving it a rule, is the decision.
DEFAULTED = {".claunch", ".python-version"}


def test_every_top_level_entry_has_a_rule_or_an_intended_default():
    t = this_repo_target()
    unruled = set()
    for path in tracked():
        grade, why = t.grade_of(path)
        if why == "default" and path != deploy_decl.DECL_PATH:
            unruled.add(path.split("/", 1)[0] if "/" in path else path)
    # Under src/ the default restarts non-Python files outside the named
    # rules (assets beside modules); that is the intended direction.
    unruled.discard("src")
    assert unruled <= DEFAULTED, sorted(unruled - DEFAULTED)


def test_a_new_top_level_entry_restarts():
    assert this_repo_target().grade_of("newdir/file.txt") == ("restart", "default")


def test_static_reloads_and_the_rest_of_src_restarts():
    t = this_repo_target()
    for path in tracked():
        if not path.startswith("src/"):
            continue
        grade = t.grade_of(path)[0]
        if path.startswith("src/claude_launcher/web/static/"):
            assert grade == "reload", path
        elif path.startswith("src/claude_launcher/workflows/") and path.count("/") == 3 \
                and path.endswith(".yaml"):
            assert grade == "none", path
        else:
            assert grade == "restart", path


@pytest.mark.parametrize(
    "path, grade",
    [
        ("README.md", "none"),
        ("tools/sweep.py", "none"),
        ("tests/conftest.py", "none"),
        (".beads/issues.jsonl", "none"),
        ("src/claude_launcher/workflows/improv-worker.yaml", "none"),
        ("src/claude_launcher/workflows/v2/improv-worker-v2.yaml", "restart"),
        ("src/claude_launcher/prompt_packs/common.md", "restart"),
        ("src/claude_launcher/web/static/app.js", "reload"),
        ("src/claude_launcher/daemon/api.py", "restart"),
        ("pyproject.toml", "restart"),
        (".claunch/workflows/improv-worker.yaml", "restart"),
        (".claunch/deploy.yaml", "none"),
    ],
)
def test_this_repository_grades(path, grade):
    assert this_repo_target().grade_of(path)[0] == grade
