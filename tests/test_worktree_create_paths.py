"""claunch-t9ska.3: every checkout claunch makes goes through
``worktree.create``, and every checkout it deletes through ``worktree_remove``.

I1 is the static check at the end: no code under ``src/claude_launcher``
but ``worktree.py`` runs ``git worktree add/remove/move``. The rest is I10
for each deletion path this change moved onto ``worktree_remove``: a real
junction inside the checkout points at a source directory with a marker
file, and the marker survives (th-a0dbf0 m-4b5f63a9).
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher import reposync, test_exec, worker_slots, worktree, worktree_remove
from claude_launcher.worktree_clone import links

pytestmark = pytest.mark.worktree

WINDOWS = sys.platform == "win32"
SRC = Path(worktree.__file__).parent


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                          check=True).stdout.strip()


def _build_repo(root):
    git("init", "-q", "-b", "master", cwd=root)
    git("config", "user.email", "t@example.com", cwd=root)
    git("config", "user.name", "t", cwd=root)
    (root / "a.txt").write_text("hi\n", encoding="utf-8")
    git("add", "-A", cwd=root)
    git("commit", "-qm", "init", cwd=root)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv(worktree.SESSION_ENV, "w1")
    monkeypatch.setattr(worktree_remove, "RETRY_SECONDS", 0)


@pytest.fixture
def repo(tmp_path, repo_template):
    return repo_template("worktree-create-paths", _build_repo, tmp_path / "repo")


@pytest.fixture
def source(tmp_path):
    src = tmp_path / "source"
    src.mkdir()
    (src / "marker.txt").write_text("keep\n", encoding="utf-8")
    return src


def _survived(src: Path) -> None:
    assert (src / "marker.txt").read_text(encoding="utf-8") == "keep\n"


def junction(target: Path, at: Path) -> None:
    at.parent.mkdir(parents=True, exist_ok=True)
    if WINDOWS:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(at), str(target)],
                       capture_output=True, check=True)
        assert links.is_junction(at)
    else:
        os.symlink(str(target), str(at), target_is_directory=True)
    assert links.is_link(at)


def _hook(repo: Path, tmp_path: Path) -> Path:
    """A create hook that records its request and adds an untracked file."""
    log = tmp_path / "hook-calls.jsonl"
    hook = tmp_path / "hook.py"
    hook.write_text(
        "import json, os, subprocess\n"
        "e = {k: os.environ.get(k, '') for k in ('CLAUNCH_WT_PATH', 'CLAUNCH_WT_BRANCH',"
        " 'CLAUNCH_WT_NEW_BRANCH', 'CLAUNCH_WT_START')}\n"
        f"open({str(log)!r}, 'a').write(json.dumps(e) + '\\n')\n"
        "args = (['worktree', 'add', '-b', e['CLAUNCH_WT_BRANCH'], e['CLAUNCH_WT_PATH']]"
        " + ([e['CLAUNCH_WT_START']] if e['CLAUNCH_WT_START'] else [])"
        " if e['CLAUNCH_WT_NEW_BRANCH'] == '1'"
        " else ['worktree', 'add', e['CLAUNCH_WT_PATH'], e['CLAUNCH_WT_BRANCH']])\n"
        "subprocess.run(['git', '-C', os.environ['CLAUNCH_WT_ROOT']] + args, check=True)\n"
        "open(os.path.join(e['CLAUNCH_WT_PATH'], 'brought.txt'), 'w').write('hook')\n",
        encoding="utf-8")
    (repo / ".claunch").mkdir(exist_ok=True)
    (repo / ".claunch" / "worktree.yaml").write_text(
        "create:\n  command: [" + json.dumps(sys.executable) + ", "
        + json.dumps(str(hook)) + "]\n  timeout: 60\n", encoding="utf-8")
    return log


# --------------------------------------------------------------------------- #
# worktree.create: plain, a detached checkout through a hook, the ?? cleanup
# --------------------------------------------------------------------------- #

def test_plain_makes_it_with_git_whatever_the_repository_declares(repo, tmp_path):
    log = _hook(repo, tmp_path)
    wt = worktree.create(repo, "p1", path=tmp_path / "p1", detach=True, plain=True,
                         purpose=worktree.PURPOSE_TEMP)
    assert not log.exists(), "the hook did not run"
    assert worktree._read_record(wt.path)["mode"] == worktree.MODE_GIT
    assert not (wt.path / "brought.txt").exists()
    assert not (wt.path / ".claude" / "settings.local.json").exists()


def test_a_detached_checkout_through_a_hook_gets_the_commit_as_an_existing_branch(repo,
                                                                                  tmp_path):
    log = _hook(repo, tmp_path)
    head = git("rev-parse", "HEAD", cwd=repo)
    wt = worktree.create(repo, "c-aaaaaa", detach=True, purpose=worktree.PURPOSE_TEMP)
    [call] = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert (call["CLAUNCH_WT_BRANCH"], call["CLAUNCH_WT_NEW_BRANCH"]) == (head, "0")
    assert git("rev-parse", "HEAD", cwd=wt.path) == head
    assert git("branch", "--list", "c-aaaaaa", cwd=repo) == ""
    # a hook's untracked file is what it brings on purpose: the temp cleanup
    # is for a clone block only
    assert (wt.path / "brought.txt").read_text(encoding="utf-8") == "hook"


# --------------------------------------------------------------------------- #
# I10 for the deletion paths moved onto worktree_remove
# --------------------------------------------------------------------------- #

def test_test_exec_checkout_and_workdir_go_and_the_junction_target_stays(repo, source, tmp_path):
    workdir = tmp_path / "run"
    workdir.mkdir()
    checkout = workdir / "checkout"
    test_exec.add_detached(str(repo), checkout, git("rev-parse", "HEAD", cwd=repo))
    record = worktree._read_record(checkout)
    assert (record["purpose"], record["mode"]) == ("session", worktree.MODE_GIT)
    junction(source, checkout / "shared")
    junction(source, workdir / "beside")          # a link beside the checkout too
    assert test_exec.remove_checkout(str(repo), workdir, checkout) is True
    assert not os.path.lexists(workdir)
    assert len(git("worktree", "list", cwd=repo).splitlines()) == 1
    _survived(source)


def test_a_worker_slot_goes_and_the_junction_target_stays(repo, source, tmp_path):
    slot = tmp_path / "slots" / "ws" / "1"
    checkout = slot / worker_slots.CHECKOUT
    test_exec.add_detached(str(repo), checkout, git("rev-parse", "HEAD", cwd=repo))
    junction(source, checkout / "shared")
    assert worker_slots._remove_tree(slot) is True
    assert not os.path.lexists(slot)
    _survived(source)


def test_another_clones_slot_checkout_goes_and_the_junction_target_stays(repo, source,
                                                                         tmp_path):
    checkout = tmp_path / "slot" / worker_slots.CHECKOUT
    test_exec.add_detached(str(repo), checkout, git("rev-parse", "HEAD", cwd=repo))
    junction(source, checkout / "shared")
    assert worker_slots._remove_foreign(checkout) is True
    assert not os.path.lexists(checkout)
    assert len(git("worktree", "list", cwd=repo).splitlines()) == 1
    _survived(source)


def test_a_slot_checkout_itself_is_not_walked(repo, tmp_path):
    """``_remove_tree`` of a directory that is a checkout (its own ``.git``)
    refuses: that one goes through the removal, not the walk."""
    checkout = tmp_path / "slot-checkout"
    test_exec.add_detached(str(repo), checkout, git("rev-parse", "HEAD", cwd=repo))
    assert worker_slots._remove_tree(checkout) is False
    assert (checkout / "a.txt").is_file()


def test_reposyncs_rebase_checkout_goes_and_the_junction_target_stays(repo, source, tmp_path,
                                                                    monkeypatch):
    seen = []

    def rebase(where, *args):
        seen.append(Path(where))
        junction(source, Path(where) / "shared")
        return True

    monkeypatch.setattr(reposync, "_ok", rebase)
    head = git("rev-parse", "HEAD", cwd=repo)
    plan = SimpleNamespace(repo=str(repo), local=head, upstream="master")
    assert reposync._rebased_tip(plan, str(tmp_path / "scratch")) == head
    [where] = seen
    assert not os.path.lexists(where)
    assert len(git("worktree", "list", cwd=repo).splitlines()) == 1
    _survived(source)


# --------------------------------------------------------------------------- #
# I1: no git worktree add/remove/move outside worktree.py
# --------------------------------------------------------------------------- #

VERBS = {"add", "remove", "move"}
#: A shell command string that runs git worktree add/remove/move.
_SHELL = re.compile(r"^\s*git\b.*\bworktree\s+(add|remove|move)\b")


def _gitty(call) -> bool:
    """A call to something named ``git`` or ``_git`` (``reposync.git``,
    ``milestone._git``, ``worktree_mod._git``...)."""
    f = call.func
    name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
    return name.lstrip("_") == "git"


def _argv_hits(items, git_context: bool):
    """``"worktree", <flags>, "add"`` in a sequence of argument nodes. A
    verb that is not a constant is a hit only where the sequence is git's
    (it holds ``"git"`` or is a git call's arguments): ``verb("worktree",
    fn)`` and ``("worktree", args.worktree)`` elsewhere are not git."""
    consts = [n.value if isinstance(n, ast.Constant) else None for n in items]
    git_context = git_context or "git" in consts
    hits = []
    for i, value in enumerate(consts):
        if value != "worktree":
            continue
        j = i + 1
        while j < len(items) and isinstance(consts[j], str) and consts[j].startswith("-"):
            j += 1
        if j >= len(items):
            continue
        if consts[j] in VERBS:
            hits.append(f"worktree {consts[j]}")
        elif consts[j] is None and git_context:
            hits.append("worktree <a verb that is not a constant>")
    return hits


def _text_of(node) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    return ""


def i1_violations(text: str):
    """``(line, what)`` for each ``git worktree add/remove/move`` the code
    runs, read from the AST so a call split over lines counts: an argv in a
    call or a list/tuple literal, and a shell command string or f-string
    passed to a call. Not seen: a verb built up apart from its list
    (``argv = ["worktree"]; argv.append(verb)``), and a command read from
    data -- a review still reads those."""
    hits = []
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Call):
            hits += [(node.lineno, h) for h in _argv_hits(node.args, _gitty(node))]
            for arg in node.args:  # the strings anywhere in it: "git ... " + p too
                for part in ast.walk(arg):
                    if _SHELL.search(_text_of(part)):
                        hits.append((node.lineno, "shell: " + _text_of(part)[:60]))
        elif isinstance(node, (ast.List, ast.Tuple)):
            hits += [(node.lineno, h) for h in _argv_hits(node.elts, False)]
    return hits


@pytest.mark.parametrize("code", [
    '_git(repo, "worktree",\n     "add", path)',
    'git(repo, "-c", "core.longpaths=true", "worktree", "remove", "--force", p)',
    'subprocess.run(["git", "-C", repo,\n                "worktree", "move", a, b])',
    'subprocess.run(f"git -C {repo} worktree add {p}", shell=True)',
    'os.system("git worktree remove " + p)',
    'reposync.git(repo, "worktree", verb, p)',
    'argv = ["git", "worktree", sub]',
])
def test_the_i1_check_sees_these_forms(code):
    assert i1_violations(code), code


@pytest.mark.parametrize("code", [
    'git(repo, "worktree", "list", "--porcelain")',
    '_git(repo, "worktree", "prune")',
    'verb("worktree", _cmd_worktree, "help")',
    'pairs = [("worktree", args.worktree)]',
    'say(f"$ git -C {repo} worktree add {p}")',
])
def test_the_i1_check_lets_these_be(code):
    assert i1_violations(code) == [], code


def test_no_module_but_worktree_py_runs_git_worktree_add_remove_or_move():
    found = []
    for path in sorted(SRC.rglob("*.py")):
        if path == SRC / "worktree.py":
            continue
        for number, what in i1_violations(path.read_text(encoding="utf-8")):
            found.append(f"{path.relative_to(SRC)}:{number}: {what}")
    assert found == []


def test_the_moved_deletion_paths_call_the_one_removal():
    """delayed_sweep and artifact_cleanup remove a registered checkout with
    :func:`worktree_remove.remove` (its I10 is test_worktree_remove's)."""
    for rel in ("delayed_sweep.py", "daemon/artifact_cleanup.py", "reposync.py",
                "test_exec.py", "milestone.py"):
        text = (SRC / rel).read_text(encoding="utf-8")
        assert "worktree_remove.remove(" in text, rel
