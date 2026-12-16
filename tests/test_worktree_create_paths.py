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
    # no creation record: removed by its git registration (claunch-t9ska.12)
    assert worktree._read_record(checkout) == {}
    junction(source, checkout / "shared")
    junction(source, workdir / "beside")          # a link beside the checkout too
    assert test_exec.remove_checkout(str(repo), workdir, checkout) is True
    assert not os.path.lexists(workdir)
    assert len(git("worktree", "list", cwd=repo).splitlines()) == 1
    _survived(source)


def test_a_slot_whose_checkout_is_kept_stays_with_its_files(repo, tmp_path, caplog):
    """The slot's checkout taken as a worktree is kept (here: another
    session owns it): the walk that follows still never enters it, so its
    unsaved file and registration stay, and the log says why
    (claunch-t9ska.12, s1433 msg-cd3c0b8b2799)."""
    import logging

    slot = tmp_path / "slots" / "ws" / "1"
    checkout = slot / worker_slots.CHECKOUT
    test_exec.add_detached(str(repo), checkout, git("rev-parse", "HEAD", cwd=repo))
    admin = worktree_remove._admin(checkout)
    (admin / worktree_remove.SCOPE_OWNER).write_text(json.dumps({"session": "someone-else"}),
                                                    encoding="utf-8")
    (checkout / "unsaved.txt").write_text("not committed\n", encoding="utf-8")
    (slot / "lease.json").write_text("{}", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="claude_launcher.worker_slots"):
        assert worker_slots._remove_tree(slot) is False
    assert (checkout / "unsaved.txt").read_text(encoding="utf-8") == "not committed\n"
    assert os.path.normcase(str(checkout)) in os.path.normcase(
        git("worktree", "list", cwd=repo))
    assert any("owner" in r.getMessage() and "someone-else" in r.getMessage()
               for r in caplog.records), [r.getMessage() for r in caplog.records]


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
# claunch worktree create: the command the canonicals direct an agent to
# (claunch-t9ska.5)
# --------------------------------------------------------------------------- #

def _create(repo, name, **kw):
    from claude_launcher import cli_worktree

    args = SimpleNamespace(name=name, repo=str(repo), branch=None, start=None, detach=False,
                           plain=False, reuse=False, json=True)
    for k, v in kw.items():
        setattr(args, k, v)
    return cli_worktree._cmd_create(args)


def _answer(capsys):
    return json.loads(capsys.readouterr().out)


def test_create_makes_a_session_checkout_the_one_removal_takes_away(repo, capsys):
    from claude_launcher import cli_worktree

    assert _create(repo, "feat", branch="w1-feat", start="master") == cli_worktree.EXIT_OK
    got = _answer(capsys)
    path = Path(got["path"])
    assert path == worktree.checkout_path(repo, "feat")
    assert (got["branch"], got["created"], got["owner"]) == ("w1-feat", True, "w1")
    assert worktree._read_record(path)["purpose"] == worktree.PURPOSE_SESSION
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=path) == "w1-feat"
    args = SimpleNamespace(target=str(path), dry_run=False, json=False)
    assert cli_worktree._cmd_remove(args) == cli_worktree.EXIT_OK
    assert not path.exists()


def test_create_refuses_an_existing_name_unless_reuse(repo, capsys):
    from claude_launcher import cli_worktree

    assert _create(repo, "again") == cli_worktree.EXIT_OK
    first = _answer(capsys)["path"]
    assert _create(repo, "again") == cli_worktree.EXIT_REFUSED
    assert "already exists" in capsys.readouterr().err
    assert _create(repo, "again", reuse=True) == cli_worktree.EXIT_OK
    got = _answer(capsys)
    assert (got["path"], got["created"]) == (first, False)


def test_create_refuses_an_existing_branch_before_making_anything(repo, capsys):
    """An existing branch would be checked out at its own tip with --start
    ignored, where `git worktree add -b` refused: refused, nothing made."""
    from claude_launcher import cli_worktree

    git("branch", "old-stack", cwd=repo)
    before = git("worktree", "list", "--porcelain", cwd=repo)
    assert _create(repo, "old-stack", start="master") == cli_worktree.EXIT_REFUSED
    assert "branch old-stack already exists" in capsys.readouterr().err
    assert _create(repo, "elsewhere", branch="old-stack") == cli_worktree.EXIT_REFUSED
    assert "branch old-stack already exists" in capsys.readouterr().err
    assert git("worktree", "list", "--porcelain", cwd=repo) == before
    assert not worktree.checkout_path(repo, "old-stack").exists()
    assert not worktree.checkout_path(repo, "elsewhere").exists()


def test_create_reuse_returns_an_existing_branch_and_says_so(repo, capsys):
    from claude_launcher import cli_worktree

    git("branch", "resume-me", cwd=repo)
    tip = git("rev-parse", "resume-me", cwd=repo)
    assert _create(repo, "resume-me", reuse=True) == cli_worktree.EXIT_OK
    got = _answer(capsys)
    assert (got["created"], got["reused_branch"]) == (True, True)
    assert git("rev-parse", "HEAD", cwd=got["path"]) == tip
    assert _create(repo, "fresh") == cli_worktree.EXIT_OK
    assert _answer(capsys)["reused_branch"] is False


def test_create_detached_ignores_a_branch_of_the_same_name(repo, capsys):
    from claude_launcher import cli_worktree

    git("branch", "same", cwd=repo)
    head = git("rev-parse", "HEAD", cwd=repo)
    assert _create(repo, "same", detach=True, start=head) == cli_worktree.EXIT_OK
    got = _answer(capsys)
    assert (got["detached"], got["reused_branch"]) == (True, False)


def test_create_detached_and_plain(repo, tmp_path, capsys):
    from claude_launcher import cli_worktree

    log = _hook(repo, tmp_path)
    head = git("rev-parse", "HEAD", cwd=repo)
    assert _create(repo, "chk", detach=True, start=head, plain=True) == cli_worktree.EXIT_OK
    got = _answer(capsys)
    assert not log.exists(), "--plain made it with git alone"
    assert (got["detached"], got["branch"], got["mode"]) == (True, "", worktree.MODE_GIT)
    assert git("rev-parse", "HEAD", cwd=got["path"]) == head
    assert git("branch", "--show-current", cwd=got["path"]) == ""


def test_create_records_no_owner_outside_a_session(repo, monkeypatch, capsys):
    from claude_launcher import cli_worktree

    monkeypatch.delenv(worktree.SESSION_ENV)
    assert _create(repo, "nobody") == cli_worktree.EXIT_OK
    assert _answer(capsys)["owner"] == ""


def test_create_refuses_outside_a_repository(tmp_path, capsys):
    from claude_launcher import cli_worktree

    (tmp_path / "plain").mkdir()
    assert _create(tmp_path / "plain", "x") == cli_worktree.EXIT_REFUSED
    assert "not inside a repository" in capsys.readouterr().err


def test_create_has_no_path_argument():
    """I15: the checkout goes under worktrees_dir; a caller cannot name it."""
    from claude_launcher import cli_worktree

    import argparse

    ap = argparse.ArgumentParser()
    cli_worktree.register(ap.add_subparsers())
    with pytest.raises(SystemExit):
        ap.parse_args(["worktree", "create", "n", "--path", "x"])


# --------------------------------------------------------------------------- #
# I1: no git worktree add/remove/move outside worktree.py
# --------------------------------------------------------------------------- #

VERBS = {"add", "remove", "move"}
#: A shell command that runs git worktree add/remove/move, anywhere in a
#: string: ``bash -c "git ..."`` and ``cmd /c "cd x && git ..."`` too.
_SHELL = re.compile(r"\bgit\b[^\n]*?\bworktree\s+(add|remove|move)\b")
#: Calls whose string arguments are shown to a person, not run: a log line
#: that echoes the command it is about to run (``say(f"$ git ...")``).
_OUTPUT = {"print", "say", "echo", "write", "warn", "warning", "info", "error",
           "debug", "exception", "log", "line", "fail", "skip"}
#: Where an argv holds ``"worktree"`` followed by something that is not a
#: constant, with no sign of git (no ``"git"`` in it, not a git call), and is
#: still not git -- by file and function. Any other such place fails: it may
#: be ``run(["worktree", verb, p])`` behind a wrapper this check cannot name.
SUSPECT_ALLOWED = {
    # ReadonlyPlan("worktree", [notes...]): a plan's name and its notes
    ("src/claude_launcher/cflow2/caps.py", "plan_readonly"),
    # verb("worktree", _cmd_worktree, help): an argparse sub-command
    ("src/claude_launcher/cli_milestone.py", "register"),
    # ("worktree", args.worktree): a request field and its value
    ("src/claude_launcher/cli_sessions.py", "_cmd_spawn"),
    # ("worktree", snap) and _preview_one(..., "worktree", snap, ...): the
    # candidate named "worktree" (--worktree previews the uncommitted tree)
    ("tools/preview_land.py", "main"),
}
#: Strings outside an output call that name the command for a person: by
#: file and function.
SHELL_ALLOWED = {
    # the [worktrees] report line tells a person what to run by hand
    ("tools/test_debris_index.py", "render"),
}


def _name(func) -> str:
    return (func.attr if isinstance(func, ast.Attribute)
            else func.id if isinstance(func, ast.Name) else "").lstrip("_")


def _flat(node):
    """The items of a list/tuple, or of ``a + b`` of lists/tuples (an argv
    put together in parts); ``None`` for anything else."""
    if isinstance(node, (ast.List, ast.Tuple)):
        return list(node.elts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _flat(node.left), _flat(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _argv_hits(items, git_context: bool):
    """``(what, suspect)`` for each ``"worktree", <flags>, <verb>`` in a
    sequence of argument nodes. A constant verb in VERBS is a hit. A verb that
    is not a constant is a hit where the sequence is git's (it holds
    ``"git"`` or is a git call's arguments), and a suspect elsewhere."""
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
            hits.append((f"worktree {consts[j]}", False))
        elif consts[j] is None:
            hits.append(("worktree <a verb that is not a constant>", not git_context))
    return hits


def _text_of(node) -> str:
    """The text of a string, an f-string, or a ``+`` of them, with ``{}``
    for each part that is not a constant (``"git -C " + r + " worktree add"``)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _text_of(node.left), _text_of(node.right)
        if left or right:
            return (left or "{}") + (right or "{}")
    return ""


def i1_findings(text: str):
    """``(line, what, function, kind)`` for each ``git worktree
    add/remove/move`` the code may run, read from the AST so a call split over
    lines counts. ``kind`` is ``"run"``, ``"suspect"`` (a non-constant verb
    with no sign of git) or ``"shell"`` (a string, not in an output call).

    Seen: an argv in a call's arguments, in a list/tuple literal, or put
    together with ``+``; any string or f-string (not a docstring, not a
    ``help=``, not an argument of an output call) holding a git worktree
    add/remove/move command, wherever in it. Not seen: an argv grown by
    ``append``/``extend`` or ``*`` unpacking of a name, and a command read
    from data -- a review still reads those."""
    tree = ast.parse(text)
    docs, quiet = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, (ast.Constant, ast.JoinedStr)):
                docs.add(id(first.value))
        if isinstance(node, ast.Call) and _name(node.func) in _OUTPUT:
            for arg in [*node.args, *(k.value for k in node.keywords)]:
                quiet.update(id(part) for part in ast.walk(arg))
        if isinstance(node, ast.keyword) and node.arg == "help":
            quiet.update(id(part) for part in ast.walk(node.value))
    found = []

    def visit(node, func: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        seqs = []
        if isinstance(node, ast.Call):
            seqs.append((node.args, _name(node.func) == "git"))
        flat = _flat(node)
        if flat is not None:
            seqs.append((flat, False))
        for items, gitty in seqs:
            for what, suspect in _argv_hits(items, gitty):
                found.append((node.lineno, what, func, "suspect" if suspect else "run"))
        if isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp)) and id(node) not in docs \
                and id(node) not in quiet and _SHELL.search(_text_of(node)):
            found.append((node.lineno, "shell: " + _text_of(node)[:60], func, "shell"))
        for child in ast.iter_child_nodes(node):
            if isinstance(node, ast.JoinedStr):
                continue  # its parts are read with it
            visit(child, func)

    visit(tree, "")
    return sorted(set(found))


def i1_violations(text: str, rel: str = ""):
    """The findings that fail the check: every ``run``, and a ``suspect`` or
    ``shell`` one not allowed for ``rel`` and its function."""
    out = []
    for line, what, func, kind in i1_findings(text):
        if kind == "suspect" and (rel, func) in SUSPECT_ALLOWED:
            continue
        if kind == "shell" and (rel, func) in SHELL_ALLOWED:
            continue
        out.append((line, what))
    return out


@pytest.mark.parametrize("code", [
    '_git(repo, "worktree",\n     "add", path)',
    'git(repo, "-c", "core.longpaths=true", "worktree", "remove", "--force", p)',
    'subprocess.run(["git", "-C", repo,\n                "worktree", "move", a, b])',
    'subprocess.run(f"git -C {repo} worktree add {p}", shell=True)',
    'os.system("git worktree remove " + p)',
    'reposync.git(repo, "worktree", verb, p)',
    'argv = ["git", "worktree", sub]',
    # claunch-t9ska.14 done criteria: a shell string that does not start
    # with git, an argv put together with +, a variable verb with no git
    'subprocess.run(["bash", "-c", f"cd {r} && git worktree add {p}"])',
    'subprocess.run(["cmd", "/c", "git -C " + r + " worktree remove --force " + p])',
    'CMD = "bash -lc \'git worktree move a b\'"',
    'subprocess.run(("git", "worktree") + (verb, p))',
    'run(["git", "-C", r] + ["worktree", "add", p])',
    'argv = ["git"] + ["worktree"] + [sub, p]',
    '_run(["worktree", verb, p])',
    'def f(v):\n    helper(r, "worktree", v, p)',
])
def test_the_i1_check_sees_these_forms(code):
    assert i1_violations(code), code


@pytest.mark.parametrize("code", [
    'git(repo, "worktree", "list", "--porcelain")',
    '_git(repo, "worktree", "prune")',
    'say(f"$ git -C {repo} worktree add {p}")',
    'self._line("checkout", f"$ git -C {repo} worktree add --detach {c} {s}")',
    'def f():\n    """Runs git worktree add, once."""',
    'ap.add_argument("--x", help="as git worktree remove does")',
])
def test_the_i1_check_lets_these_be(code):
    assert i1_violations(code) == [], code


def test_a_suspect_is_let_be_only_where_it_is_allowed():
    code = 'def register(s):\n    verb("worktree", _cmd_worktree, "help")'
    assert i1_violations(code, "src/claude_launcher/cli_milestone.py") == []
    assert i1_violations(code, "src/claude_launcher/other.py")


def _scanned():
    repo = SRC.parents[1]
    paths = [p for p in sorted(SRC.rglob("*.py")) if p != SRC / "worktree.py"]
    return repo, paths + sorted((repo / "tools").glob("*.py"))


def test_no_module_but_worktree_py_runs_git_worktree_add_remove_or_move():
    """src and tools/ (claunch-t9ska.14)."""
    repo, paths = _scanned()
    assert any(p.parent.name == "tools" for p in paths)
    found = []
    for path in paths:
        rel = path.relative_to(repo).as_posix()
        for number, what in i1_violations(path.read_text(encoding="utf-8"), rel):
            found.append(f"{rel}:{number}: {what}")
    assert found == []


def test_every_allowed_place_is_still_there():
    """An allow-list entry whose finding went away is removed with it."""
    repo, paths = _scanned()
    seen = set()
    for path in paths:
        rel = path.relative_to(repo).as_posix()
        for _, _, func, kind in i1_findings(path.read_text(encoding="utf-8")):
            seen.add((kind, rel, func))
    assert {("suspect", *k) for k in SUSPECT_ALLOWED} <= seen
    assert {("shell", *k) for k in SHELL_ALLOWED} <= seen


def test_the_moved_deletion_paths_call_the_one_removal():
    """delayed_sweep and artifact_cleanup remove a registered checkout with
    :func:`worktree_remove.remove` (its I10 is test_worktree_remove's)."""
    for rel in ("delayed_sweep.py", "daemon/artifact_cleanup.py", "reposync.py",
                "test_exec.py", "milestone.py"):
        text = (SRC / rel).read_text(encoding="utf-8")
        assert "worktree_remove.remove(" in text, rel


# --------------------------------------------------------------------------- #
# I3: no workflow canonical or prompt pack tells an agent to run git worktree
# add/remove/move (claunch-t9ska.5). They direct `claunch worktree create` /
# `claunch worktree remove`. src and tools/ are I1's (above); this reads prose.
# --------------------------------------------------------------------------- #

#: The command in prose, after backticks are dropped and every run of
#: whitespace (a line break in a wrapped paragraph too) is one space.
_PROSE = re.compile(r"\bgit\b(?:\s+-[Cc]\s+\S+)*\s+worktree\s+(add|remove|move)\b")
#: Sentences that name the command and are not an instruction to run it: by
#: file name (the package canonical and its project-layer copy alike) and a
#: fragment of the collapsed text around the match.
PROSE_ALLOWED = {
    # a prohibition: the scope checkout is made by the milestone command
    ("milestone-scope-v2.yaml", "git worktree add 를 직접 부르지 않는다"),
    # a measurement record: 12 worktree creations inside a shared folder
    ("mcp-vm.md", "git worktree add 12 times"),
}


def _prose_roots():
    repo = SRC.parents[1]
    return repo, [SRC / "workflows", SRC / "prompt_packs", repo / ".claunch" / "workflows"]


def i3_findings(text: str):
    """``(match, context)`` for each git worktree add/remove/move in ``text``,
    on the collapsed text (so a command wrapped over two lines counts)."""
    flat = re.sub(r"\s+", " ", text.replace("`", " "))
    return [(m.group(0), flat[max(0, m.start() - 60): m.end() + 60])
            for m in _PROSE.finditer(flat)]


def i3_violations(text: str, name: str = ""):
    return [(what, around) for what, around in i3_findings(text)
            if not any(name == n and frag in around for n, frag in PROSE_ALLOWED)]


def _prose_files():
    repo, roots = _prose_roots()
    out = []
    for root in roots:
        if root.is_dir():
            out += [p for p in sorted(root.rglob("*")) if p.suffix in (".yaml", ".yml", ".md")]
    return repo, out


@pytest.mark.parametrize("text", [
    "공유면 `git worktree add .claude/worktrees/<이름> -b <브랜치>`로 만든다",
    "    git worktree add --detach \"$CLAUNCH_SCRATCH/self-merge\" <T>",
    "`git -C <repo> worktree remove --force <경로>`로 지운다",
    "분리 워크트리(`git worktree add\n      --detach <경로> <tip>`)에서",
    "스택 워크트리를 치운다(`git worktree\nremove <경로>`).",
    "git worktree move a b",
])
def test_the_i3_check_sees_these_forms(text):
    assert i3_violations(text, "x.yaml"), text


@pytest.mark.parametrize("text", [
    "`claunch worktree create <이름> --json`으로 만든다",
    "`claunch worktree remove <경로>`로 지운다",
    "`git worktree list`에 그 경로가 나오는 것",
    "그 뒤 `git worktree prune`을 돌린다",
    "git으로 직접 지우거나 강제(`--force`)로 지우지 않는다",
])
def test_the_i3_check_lets_these_be(text):
    assert i3_violations(text, "x.yaml") == [], text


def test_an_allowed_sentence_is_let_be_only_in_its_file():
    text = "기록으로 자기 체크아웃만 지운다. `git worktree add` 를 직접 부르지 않는다 — 생성 훅과"
    assert i3_violations(text, "milestone-scope-v2.yaml") == []
    assert i3_violations(text, "stack-v2.yaml")


def test_no_workflow_or_prompt_pack_tells_an_agent_to_run_git_worktree_add_remove_or_move():
    """workflows/*.yaml, workflows/v2/*.yaml, prompt_packs/*.md and this
    repository's project layer (claunch-t9ska.5)."""
    repo, paths = _prose_files()
    assert any(p.suffix == ".md" for p in paths) and any(p.parent.name == "v2" for p in paths)
    found = []
    for path in paths:
        for what, around in i3_violations(path.read_text(encoding="utf-8"), path.name):
            found.append(f"{path.relative_to(repo).as_posix()}: {what} -- ...{around}...")
    assert found == []


def test_every_allowed_sentence_is_still_there():
    """A PROSE_ALLOWED entry whose sentence went away is removed with it."""
    _, paths = _prose_files()
    seen = set()
    for path in paths:
        for _, around in i3_findings(path.read_text(encoding="utf-8")):
            seen.update((n, frag) for n, frag in PROSE_ALLOWED if n == path.name and frag in around)
    assert seen == PROSE_ALLOWED
