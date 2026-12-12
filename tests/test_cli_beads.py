"""``claunch beads``: one board per repository, reached from any worktree.

``br`` discovers its database in the current directory, and a git worktree
has the tracked JSONL but no database — so without help every worktree
would grow a board of its own. These tests pin the three things the
passthrough adds: the root it resolves (git's common dir, so a worktree
answers with the main checkout), the ``--db``/``--actor`` it stamps on, and
the rebuild-from-JSONL it performs when the database is missing.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from claude_launcher import cli_beads, workspaces

REAL_RUN = subprocess.run


def git(*args, cwd):
    return REAL_RUN(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    )


def _build_repo(root):
    git("init", "-q", cwd=root)
    git("config", "user.email", "t@example.com", cwd=root)
    git("config", "user.name", "t", cwd=root)
    (root / "a.txt").write_text("hi\n", encoding="utf-8")
    git("add", "-A", cwd=root)
    git("commit", "-qm", "init", cwd=root)


@pytest.fixture
def repo(tmp_path, repo_template):
    return repo_template("cli-beads", _build_repo, tmp_path / "repo")


@pytest.fixture
def worktree(repo, tmp_path):
    path = tmp_path / "wt"
    git("worktree", "add", "-q", str(path), "-b", "wt", cwd=repo)
    return path


def _resolved(path: Path) -> Path:
    return Path(os.path.realpath(str(path)))


# --------------------------------------------------------------------------- #
# where the board is
# --------------------------------------------------------------------------- #
@pytest.mark.worktree
def test_a_worktree_resolves_to_the_main_checkout(repo, worktree):
    """The whole reason for the passthrough: from a worktree, the board is
    the main checkout's, not one the worktree would otherwise grow."""
    assert _resolved(cli_beads.repo_root(str(worktree))) == _resolved(repo)
    assert _resolved(cli_beads.repo_root(str(repo))) == _resolved(repo)


def test_a_directory_git_does_not_claim_falls_back_to_its_workspace(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.setattr(
        cli_beads.workspaces, "owning",
        lambda path, doc=None: workspaces.Workspace(name="p", path=str(plain)),
    )
    assert cli_beads.repo_root(str(plain)) == plain


def test_a_directory_nobody_claims_has_no_board(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.setattr(cli_beads.workspaces, "owning", lambda path, doc=None: None)
    assert cli_beads.repo_root(str(plain)) is None


# --------------------------------------------------------------------------- #
# what gets run
# --------------------------------------------------------------------------- #
def test_every_call_names_the_root_database(tmp_path):
    root = tmp_path / "r"
    (cmd,) = cli_beads.plan(
        ["list", "--json"], root, actor=None, db_exists=True, jsonl_exists=True
    )
    assert cmd[:2] == [cli_beads.BINARY, "--db"]
    assert cmd[2] == str(root / ".beads" / "beads.db")
    assert cmd[3:] == ["list", "--json"]


def test_the_session_becomes_the_actor_unless_the_caller_set_one(tmp_path):
    root = tmp_path / "r"
    (cmd,) = cli_beads.plan(["create", "x"], root, "s45", True, True)
    assert cmd[3:5] == ["--actor", "s45"]
    (cmd,) = cli_beads.plan(
        ["create", "x", "--actor", "me"], root, "s45", True, True
    )
    assert cmd.count("--actor") == 1 and "s45" not in cmd


def test_init_passes_straight_through(tmp_path):
    """``init`` is how a board is first made; it must not trip the rebuild.
    Without ``--shared-server`` it is refused (claunch-f9sd1 -- see
    ``test_beads_shared_server_switch``)."""
    root = tmp_path / "r"
    cmds = cli_beads.plan(
        ["init", "--prefix", "x", "--shared-server"], root, "s45",
        db_exists=False, jsonl_exists=False
    )
    assert len(cmds) == 1 and cmds[0][-4:] == [
        "init", "--prefix", "x", "--shared-server"]


def test_a_missing_database_is_rebuilt_from_the_tracked_jsonl(tmp_path):
    """A fresh clone, or the main checkout right after the board's first
    merge: the JSONL is there, the (ignored) database is not. The caller's
    command runs third, after init and import, under the recorded prefix."""
    root = tmp_path / "r"
    beads = root / ".beads"
    beads.mkdir(parents=True)
    (beads / "config.yaml").write_text(
        "# Beads Project Configuration\nissue_prefix: claunch\n", encoding="utf-8"
    )
    cmds = cli_beads.plan(["ready", "--json"], root, "s1", False, True)
    db = str(beads / "beads.db")
    assert cmds[0] == ["bd", "--db", db, "init", "--prefix", "claunch",
                       "--shared-server"]
    # The import sequence, from cli_beads.import_plan -- one definition for
    # this and init_board, so the two boards a rebuild can make are the same.
    assert [c[3] for c in cmds[1:-1]] == ["config", "config", "import", "dolt"]
    assert cmds[-1] == ["bd", "--db", db, "--actor", "s1", "ready", "--json"]


def test_the_rebuild_prefix_falls_back_to_the_root_name(tmp_path):
    root = tmp_path / "My Repo"
    (root / ".beads").mkdir(parents=True)
    cmds = cli_beads.plan(["list"], root, None, False, True)
    assert cmds[0][-2:] == ["my-repo", "--shared-server"]


def test_nothing_to_rebuild_from_is_a_refusal_not_a_new_board(tmp_path):
    with pytest.raises(cli_beads.BeadsError, match="no board"):
        cli_beads.plan(["list"], tmp_path / "r", None, False, False)


# --------------------------------------------------------------------------- #
# end to end, with br faked
# --------------------------------------------------------------------------- #
@pytest.fixture
def fake_br(monkeypatch):
    """Record every ``br`` launch; let git through so root resolution is real."""
    seen: list = []

    def run(cmd, **kwargs):
        if cmd and cmd[0] == "git":
            return REAL_RUN(cmd, **kwargs)
        seen.append({"cmd": list(cmd), "cwd": kwargs.get("cwd")})
        return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(cli_beads.subprocess, "run", run)
    monkeypatch.setattr(cli_beads.shutil, "which", lambda name: r"C:\bin\br.exe")
    return seen


@pytest.mark.worktree
def test_from_a_worktree_the_command_runs_against_the_main_board(
    repo, worktree, fake_br, monkeypatch
):
    beads = repo / ".beads"
    beads.mkdir()
    (beads / "beads.db").write_bytes(b"")
    monkeypatch.setenv(cli_beads.SESSION_ENV, "s7")
    assert cli_beads.run(["show", "claunch-1"], cwd=str(worktree)) == 0
    (launch,) = fake_br
    db = Path(launch["cmd"][2])
    assert _resolved(db) == _resolved(beads / "beads.db")
    assert launch["cmd"][3:] == ["--actor", "s7", "show", "claunch-1"]
    assert launch["cwd"] == str(worktree)


def _board(repo) -> str:
    """A checkout that holds a board, for a test that calls ``_cmd``.

    ``_cmd`` without ``board_cwd`` resolves the board from the process's
    working directory. That passed wherever pytest ran inside a checkout
    with a board and failed on the Windows pool, whose checkout holds none:
    the answer was 'not inside a registered workspace ...' before the line
    under test was reached (claunch-z9mz0)."""
    (repo / ".beads").mkdir()
    (repo / ".beads" / "beads.db").write_bytes(b"")
    return str(repo)


def test_without_br_installed_the_answer_is_an_error_not_a_stack(
    repo, monkeypatch, capsys
):
    monkeypatch.setattr(cli_beads.shutil, "which", lambda name: None)
    ns = type("NS", (), {"args": ["list"], "board_cwd": _board(repo)})()
    assert cli_beads._cmd(ns) == 2
    assert "not installed" in capsys.readouterr().err


def test_a_failed_rebuild_step_stops_before_the_callers_command(
    repo, monkeypatch, capsys
):
    beads = repo / ".beads"
    beads.mkdir()
    (beads / "issues.jsonl").write_text("", encoding="utf-8")
    seen = []

    def run(cmd, **kwargs):
        if cmd and cmd[0] == "git":
            return REAL_RUN(cmd, **kwargs)
        seen.append(list(cmd))
        code = 1 if "init" in cmd else 0
        return type("Done", (), {"returncode": code, "stdout": "", "stderr": "boom"})()

    monkeypatch.setattr(cli_beads.subprocess, "run", run)
    monkeypatch.setattr(cli_beads.shutil, "which", lambda name: r"C:\bin\br.exe")
    assert cli_beads.run(["list"], cwd=str(repo)) == 1
    assert len(seen) == 1 and "init" in seen[0]
    assert "rebuilding the board" in capsys.readouterr().err


def test_the_cli_registers_the_subcommand():
    from claude_launcher import cli

    ns = cli.build_parser().parse_args(["beads", "ready", "--json"])
    assert ns.args == ["ready", "--json"]
    assert ns.func is cli_beads._cmd


def test_explicit_board_directory_uses_original_board_from_another_repo(
    repo, tmp_path, fake_br, monkeypatch
):
    from claude_launcher import cli

    beads = repo / ".beads"
    beads.mkdir()
    (beads / "beads.db").write_bytes(b"")
    other = tmp_path / "other"
    other.mkdir()
    _build_repo(other)
    (other / ".beads").mkdir()
    (other / ".beads" / "beads.db").write_bytes(b"")
    monkeypatch.chdir(other)
    ns = cli.build_parser().parse_args(
        ["beads", "--board-cwd", str(repo), "show", "claunch-1"]
    )
    assert ns.func(ns) == 0
    assert _resolved(Path(fake_br[-1]["cmd"][2])) == _resolved(beads / "beads.db")


def test_explicit_board_directory_must_exist(tmp_path, fake_br, capsys):
    from claude_launcher import cli

    ns = cli.build_parser().parse_args(
        ["beads", "--board-cwd", str(tmp_path / "missing"), "list"]
    )
    assert ns.func(ns) == 2
    assert "board directory does not exist" in capsys.readouterr().err
    assert not fake_br


def test_selected_worktree_defaults_to_original_board_and_checks_identity(
        repo, tmp_path, fake_br, monkeypatch, capsys):
    from claude_launcher import cli
    from claude_launcher.daemon import work_location

    beads = repo / ".beads"
    beads.mkdir()
    (beads / "beads.db").write_bytes(b"")
    other = tmp_path / "other"
    other.mkdir()
    _build_repo(other)
    (other / ".beads").mkdir()
    (other / ".beads" / "beads.db").write_bytes(b"")
    monkeypatch.chdir(other)
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    record = {"board_cwd": str(repo), "board_db": str(beads / "beads.db")}
    monkeypatch.setattr(work_location, "read", lambda session: record)
    ns = cli.build_parser().parse_args(["beads", "show", "claunch-1"])
    assert ns.func(ns) == 0
    assert _resolved(Path(fake_br[-1]["cmd"][2])) == _resolved(beads / "beads.db")
    record["board_db"] = str(other / ".beads" / "beads.db")
    assert ns.func(ns) == 2
    assert "different database" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# --status: the one value the passthrough checks
#
# ``br`` matches a ``--status`` value literally without comparing it to any
# vocabulary, so an unknown one is not an error: the filter answers
# ``total: 0`` with exit 0, and a write stores it and drops the issue out
# of every status filter and out of ``ready``. "I could not read your
# question" and "there is nothing" arrive identical (claunch-6s1h).
# --------------------------------------------------------------------------- #
STATUS_ARG_FORMS = [
    (["list", "--status", "in_ready"], ["in_ready"]),
    (["list", "--status", "in_review"], ["in_review"]),
    (["list", "--status=in_review"], ["in_review"]),
    (["list", "-s", "in_review"], ["in_review"]),
    (["list", "-sin_review"], ["in_review"]),
    (["list", "-s=in_review"], ["in_review"]),
    (["list", "--status", "open", "--status", "blocked"], ["open", "blocked"]),
    (["list", "--json"], []),
    # after a bare ``--`` everything is a positional, not a flag
    (["search", "--", "--status", "open"], []),
    # a value that merely contains the word is not a flag
    (["list", "--desc-contains", "--status open"], []),
]


@pytest.mark.parametrize("args,expected", STATUS_ARG_FORMS)
def test_the_status_values_are_read_out_of_every_spelling(args, expected):
    assert cli_beads.status_values(args) == expected


def test_a_comma_list_is_accepted_because_bd_makes_it_the_only_multi_form():
    """The shape claunch used to refuse, and now must accept.

    ``br`` read a comma as part of one status nothing was in (claunch-6s1h),
    so the check refused it. ``bd`` is the opposite -- its own ``list --help``
    says "Comma-separated for multiple: --status open,in_progress. Note:
    repeating -s/--status silently overwrites the previous value", and that
    was measured on 1.3.4: with one open and one closed issue,
    ``--status open --status closed --all`` answered only the closed one while
    ``--status open,closed --all`` answered both. Refusing the comma here
    would refuse the only spelling that filters.
    """
    cli_beads.check_statuses(["list", "--status", "in_progress,in_review"])
    cli_beads.check_statuses(["list", "--status", "open,closed,in_ready"])


def test_a_comma_list_with_one_unknown_part_is_refused():
    """Accepting the comma form must not accept a typo inside it."""
    with pytest.raises(cli_beads.BeadsError) as exc:
        cli_beads.check_statuses(["list", "--status", "open,in_reviw"])
    message = str(exc.value)
    assert "in_reviw" in message and "comma" in message.lower()


def test_a_space_separated_list_is_refused():
    with pytest.raises(cli_beads.BeadsError) as exc:
        cli_beads.check_statuses(["list", "--status", "in_progress in_review"])
    assert "space" not in str(exc.value).lower() or "unknown status" in str(exc.value)


def test_an_unknown_status_is_refused_and_the_valid_ones_are_named():
    """The control that established the mechanism: a name that is not a
    status at all, with no comma to blame."""
    with pytest.raises(cli_beads.BeadsError) as exc:
        cli_beads.check_statuses(["list", "--status", "bogus_status"])
    message = str(exc.value)
    assert "bogus_status" in message
    for status in cli_beads.STATUSES:
        assert status in message


def test_the_repeated_flag_form_is_joined_into_the_form_bd_filters_with(tmp_path):
    """The repeated form is what every workflow is written with, and on bd it
    silently keeps only the last value. ``plan`` joins it before the binary
    sees it, so the charts keep working and the filter means what it says.
    """
    root = tmp_path / "r"
    (cmd,) = cli_beads.plan(
        ["list", "--status", "in_progress", "--status", "in_review", "--json"],
        root, actor=None, db_exists=True, jsonl_exists=True,
    )
    assert cmd[3:] == [
        "list", "--status=in_progress,in_review", "--json"
    ]


def test_the_join_happens_only_where_status_is_a_filter(tmp_path):
    """On ``update`` the flag SETS a status. Joining there would ask bd to
    store the literal ``closed,tombstone`` -- a status no board has."""
    root = tmp_path / "r"
    (cmd,) = cli_beads.plan(
        ["update", "claunch-1", "--status", "closed"],
        root, actor="s1", db_exists=True, jsonl_exists=True,
    )
    assert "--status" in cmd and "--status=closed" not in " ".join(cmd)
    assert cli_beads.join_status_values(
        ["update", "x", "--status", "closed", "--status", "tombstone"]
    ) == ["update", "x", "--status", "closed", "--status", "tombstone"]


def test_one_status_flag_is_passed_through_untouched(tmp_path):
    """The common call must be byte-identical -- a rewrite that fired on one
    flag would change every listing the dashboard makes."""
    args = ["list", "--status", "in_review", "--limit", "0", "--json"]
    assert cli_beads.join_status_values(args) == args


def test_a_typo_on_the_write_path_never_reaches_br(tmp_path):
    """The expensive half: ``br update --status in_reviw`` returns 0 and
    stores the typo, after which the issue is in no status filter and in
    no ``ready`` list. The refusal happens in ``plan``, so nothing runs."""
    with pytest.raises(cli_beads.BeadsError, match="in_reviw"):
        cli_beads.plan(
            ["update", "claunch-1", "--status", "in_reviw"],
            tmp_path / "r", "s1", db_exists=True, jsonl_exists=True,
        )


def test_the_refusal_is_exit_2_with_the_message_on_stderr(repo, monkeypatch, capsys):
    """A typo inside a comma list is still a refusal, and it exits 2.

    The value used to be ``in_progress,in_review`` -- which the check now
    ACCEPTS, because bd's only multi-status filter is the comma form. So the
    fixture is a value with one real status and one typo: the shape that
    actually reaches this path.
    """
    monkeypatch.setattr(cli_beads.shutil, "which", lambda name: r"C:\bin\bd.exe")
    ns = type("NS", (), {"args": ["list", "--status", "in_progress,in_reviw"],
                         "board_cwd": _board(repo)})()
    assert cli_beads._cmd(ns) == 2
    err = capsys.readouterr().err
    assert "unknown status" in err and "in_reviw" in err


# --------------------------------------------------------------------------- #
# the vocabulary's two sources — a hardcoded list that goes stale silently
# would be the same defect this check exists to stop
# --------------------------------------------------------------------------- #
def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def test_every_status_on_the_tracked_board_is_in_the_vocabulary():
    """Source one: the board itself. ``.beads/issues.jsonl`` is tracked, so
    a status somebody wrote onto the board is visible here."""
    import json

    jsonl = _repo_root() / ".beads" / "issues.jsonl"
    if not jsonl.is_file():
        pytest.skip("no tracked board in this checkout")
    seen = set()
    for line in jsonl.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            status = json.loads(line).get("status")
        except ValueError:
            continue
        if status:
            seen.add(status)
    assert seen <= set(cli_beads.STATUSES), (
        f"the board holds statuses the wrapper would refuse: "
        f"{sorted(seen - set(cli_beads.STATUSES))}"
    )


def test_every_status_the_canon_workflows_name_is_in_the_vocabulary():
    """Source two: the transition rules. A workflow that prescribes a
    ``--status`` the wrapper refuses would make the prescription fail at
    exit 2 — the loud half of the same defect, but still a defect."""
    import re

    canon = _repo_root() / "src" / "claude_launcher" / "workflows"
    if not canon.is_dir():
        pytest.skip("no packaged workflows in this checkout")
    pattern = re.compile(r"--status[ =]([A-Za-z_,]+)")
    seen = set()
    for path in sorted(canon.glob("*.yaml")):
        for value in pattern.findall(path.read_text(encoding="utf-8")):
            seen.add(value)
    unknown = sorted(v for v in seen if v not in cli_beads.STATUSES)
    assert not unknown, (
        f"the canon workflows prescribe --status values the wrapper "
        f"refuses: {unknown}"
    )


# --------------------------------------------------------------------------- #
# free-text values that begin with '-'
#
# ``br``'s parser reads a value beginning with ``-`` as another option, so
# ``--description "---\nworkspace: ...\n---\n..."`` is refused at parse time
# with ``unexpected argument '---...' found`` and nothing is written. That is
# what a session-minted issue looks like in a registered workspace: the
# workspace front matter opens with the YAML fence (beads_meta.render), so
# every mint in one failed, leaving a daemon log warning and a session with
# no issue (claunch-c7oad; 63 in the daemon log between 2026-09-18 and
# 2026-09-22). ``plan`` binds those values to their option with ``=``, the
# one spelling clap reads as a value whatever it starts with.
# --------------------------------------------------------------------------- #
FENCED = "---\nworkspace: claude-launcher\n---\n## 목표\nfix it"


def _board_outside_home(name: str):
    """A throwaway board whose directory is NOT under ``$HOME``.

    ``bd`` discovers a board by walking UP from its cwd, so a board created
    under the running user's home is shadowed by whatever ``~/.beads`` holds
    there -- measured on this machine: ``bd --db <under-home>/.beads/beads.db
    init`` exits 1 with ``Found existing database: ~/.beads/beads.db``, and
    the very same argv in ``/tmp`` exits 0. pytest's default basetemp is
    under ``/tmp``, but ``--basetemp`` may point anywhere, and a suite run
    with one under the home directory would turn these tests red for a reason
    that has nothing to do with the code.

    The directory is created and left for the OS to reap: these tests run
    against the real binary and the board has to outlive the call.

    "Outside home" holds on POSIX only. On Windows ``tempfile`` answers
    ``%LOCALAPPDATA%/Temp``, which IS under the home directory, so the walk
    up still reaches ``~/.beads`` -- and once that directory holds an
    ``embeddeddolt/`` (it did on this machine from 2026-11-25), ``bd where``
    answers ``~/.beads`` even with ``--db`` given, ``create`` fails on the
    home board's missing ``issue_prefix`` and ``list --status in_review``
    reads a board that is not this one (claunch-0vtm9.4.1.1.1). The
    directory is therefore not what keeps the board this test's own:
    ``BEADS_DIR`` is (``_bd_env``), which bd reads before any discovery.
    """
    import tempfile

    root = Path(tempfile.mkdtemp(prefix=f"{name}-"))
    return root


def _bd_env(root: Path) -> dict:
    """The environment that pins ``bd`` to the board at ``root``: a copy of
    the current one with ``BEADS_DIR`` set, so no walk up from the cwd can
    hand bd another board (see ``_board_outside_home``)."""
    return {**os.environ, "BEADS_DIR": str(root / ".beads")}


@pytest.fixture(scope="module")
def _initialized_board(tmp_path_factory):
    """The run's one initialized board (``tests/_bd_template.py``): built
    once across every xdist worker and every module that asks, and copied by
    ``fresh_board``. ``init`` is 20 to 50 s on this machine. Measured: a
    copied board is a board of its own -- an issue created in the copy is not
    in the original, and nothing in ``.beads`` names the directory it was
    made in. The template is built with ``BEADS_DIR`` pinned to it, for the
    reason ``_board_outside_home`` gives."""
    import shutil as _shutil

    from _bd_template import template

    if _shutil.which(cli_beads.BINARY) is None:
        pytest.skip(f"{cli_beads.BINARY} is not installed on this machine")
    return template(tmp_path_factory)


@pytest.fixture
def fresh_board(_initialized_board, monkeypatch, tmp_path_factory):
    """A just-initialized board of this test's own: a copy of the module's.

    On ``/dev/shm`` where ``tests/_bd_template.py`` puts boards (outside
    ``$HOME`` too), else ``_board_outside_home``; given back when the test
    ends. ``BEADS_DIR`` is set for the test here, once, so every ``bd`` the
    test starts without its own ``env`` reads this board and no other."""
    import shutil as _shutil

    from _bd_template import board_dir, on_shm, release

    root = (board_dir(tmp_path_factory, "bd-board") if on_shm()
            else _board_outside_home("bd-board"))
    _shutil.copytree(_initialized_board, root, dirs_exist_ok=True)
    monkeypatch.setenv("BEADS_DIR", _bd_env(root)["BEADS_DIR"])
    yield root
    release(root)

BIND_FORMS = [
    # the shape that failed, and the two other spellings of the same option
    (["create", "t", "--description", FENCED], ["create", "t", f"--description={FENCED}"]),
    (["create", "t", "-d", FENCED], ["create", "t", f"-d={FENCED}"]),
    (["create", "t", "--body", FENCED], ["create", "t", f"--body={FENCED}"]),
    # the other free-text options, each on the subcommand that offers it
    (["update", "i-1", "--notes", "-n"], ["update", "i-1", "--notes=-n"]),
    (["close", "i-1", "--reason", "-- merged abc"], ["close", "i-1", "--reason=-- merged abc"]),
    (["close", "i-1", "-r", "-- merged abc"], ["close", "i-1", "-r=-- merged abc"]),
    # a value that does not begin with '-' keeps the argument list it had
    (["create", "t", "--description", "plain"], ["create", "t", "--description", "plain"]),
    # an option that is not free text is left alone: its value is a status,
    # an id or a number, and binding it would only make a failure less legible
    (["update", "i-1", "--assignee", "s1"], ["update", "i-1", "--assignee", "s1"]),
    # already bound by the caller
    ([f"--description={FENCED}"], [f"--description={FENCED}"]),
    # nothing follows the option: br's own refusal is the right answer
    (["create", "t", "--description"], ["create", "t", "--description"]),
    # after a bare '--' everything is a positional, so nothing is an
    # option's value — including a word that is spelled like one
    (["search", "--", "--description", "-x"], ["search", "--", "--description", "-x"]),
]


@pytest.mark.parametrize("args,expected", BIND_FORMS)
def test_a_free_text_value_is_bound_to_its_option_when_it_begins_with_a_dash(
    args, expected
):
    assert cli_beads.bind_text_values(args) == expected


def test_the_binding_happens_in_plan_so_every_caller_gets_it(tmp_path):
    """The daemon composes its ``br`` calls through ``Board.br`` and the CLI
    through ``run``; both meet in ``plan``, which is why the fix is here and
    not at the four call sites that write a description."""
    (cmd,) = cli_beads.plan(
        ["create", "t", "--type", "task", "--description", FENCED,
         "--assignee", "s1", "--json"],
        tmp_path / "r", "s1", db_exists=True, jsonl_exists=True,
    )
    assert cmd[5:] == [
        "create", "t", "--type", "task", f"--description={FENCED}",
        "--assignee", "s1", "--json",
    ]


def test_the_daemon_composed_description_is_the_shape_that_needs_binding():
    """The two modules read together: what ``compose_description`` writes for
    a session in a registered workspace opens with the fence, which is the
    value ``plan`` has to bind. Without this the fix and the failure could
    drift apart — a change to the front matter format would leave the test
    above passing on a string nothing produces."""
    from claude_launcher.daemon import beads as beads_mod

    description = beads_mod.compose_description(
        "do the thing", name="s689", parent="s469", workspace="claude-launcher"
    )
    assert description.startswith("---")
    (cmd,) = cli_beads.plan(
        ["create", "t", "--description", description],
        Path("r"), "s689", db_exists=True, jsonl_exists=True,
    )
    assert cmd[-1] == f"--description={description}"
    assert description not in cmd


def test_br_itself_accepts_the_bound_form(fresh_board):
    """The claim the unit tests above cannot make: that the spelling ``plan``
    produces is the one ``br``'s parser takes. Run against a throwaway board,
    so it touches nothing this repository tracks.

    The unbound form is what made the binding necessary: br 0.2.14 refused
    it with ``unexpected argument``. br 0.7.1 takes it, so whether it is
    refused depends on the installed version and is only checked for the
    words when it is. The bound form is the one that must work on both."""
    import shutil as _shutil

    if _shutil.which(cli_beads.BINARY) is None:
        pytest.skip(f"{cli_beads.BINARY} is not installed on this machine")
    root = fresh_board
    db = str(root / ".beads" / "beads.db")

    def br(args, **kwargs):
        # ``encoding`` explicitly: the console default on this machine is
        # cp949, which mangles the Korean headings the daemon's own
        # description carries and would fail this test on the decode rather
        # than on what it is asking about.
        return REAL_RUN([cli_beads.BINARY, "--db", db, *args], cwd=str(root),
                        capture_output=True, text=True, encoding="utf-8",
                        **kwargs)

    # ``init`` ran once for the module (``_initialized_board``); this is a copy.
    unbound = br(["create", "unbound", "--type", "task", "--priority", "2",
                  "--description", FENCED])
    if unbound.returncode != 0:
        assert "unexpected argument" in (unbound.stderr + unbound.stdout)

    bound = br(["create", "bound", "--type", "task", "--priority", "2",
                f"--description={FENCED}", "--json"])
    assert bound.returncode == 0, bound.stderr
    import json

    assert json.loads(bound.stdout)["description"] == FENCED


# --------------------------------------------------------------------------- #
# free text that arrives as a positional argument
#
# Two subcommands take their free text positionally: ``create "<title>"`` and
# ``comments add <id> "<text>"``. A positional beginning with ``-`` is read by
# the binary's parser as an option and the command is refused — which is what
# happens to an evidence bundle written the way the workflows ask for it, as
# lines of ``(axis, tree, value)``, because such a line opens with ``-``
# (claunch-c7oad.1).
#
# The two verbs need DIFFERENT spellings on bd, and both were measured on
# 1.3.4 (see ``flag_text_positionals``):
#
#   create        ``--title=<text>`` -- it refuses a dash-leading positional
#                 even behind ``--`` (``title looks like a flag``)
#   comments add  ``-- <text>``      -- bd has no ``--message`` at all
#                 (``unknown flag: --message``); ``--`` stores the text as-is
#
# br had ``create --title`` and ``comments add --message``, so this table used
# to expect ``--message=`` for both. That spelling exits 1 on bd, which is
# what ``test_br_itself_takes_the_moved_form...`` caught against the real
# binary.
# --------------------------------------------------------------------------- #
DASH_TITLE = "-로 시작하는 제목"
DASH_BODY = "- branch: s689-x\n- tip: abc1234"

MOVE_FORMS = [
    # the two shapes that failed
    (
        ["create", DASH_TITLE, "--type", "bug", "--priority", "3"],
        ["create", f"--title={DASH_TITLE}", "--type", "bug", "--priority", "3"],
    ),
    (
        ["comments", "add", "i-1", DASH_BODY, "--json"],
        ["comments", "add", "i-1", "--json", "--", DASH_BODY],
    ),
    # the id is found past an option that takes a value, not by position
    (
        ["comments", "add", "--author", "s689", "i-1", DASH_BODY],
        ["comments", "add", "--author", "s689", "i-1", "--", DASH_BODY],
    ),
    # several TEXT positionals join with one space, which is what br does
    # with them itself
    (
        ["comments", "add", "i-1", "- a", "- b", "--json"],
        ["comments", "add", "i-1", "--json", "--", "- a - b"],
    ),
    # a value bound by '=' does not hide the token after it
    (
        ["create", "--description=-x", DASH_TITLE],
        ["create", "--description=-x", f"--title={DASH_TITLE}"],
    ),
    # text that does not begin with '-' is left where the caller put it
    (["create", "plain", "--type", "task"], ["create", "plain", "--type", "task"]),
    (["comments", "add", "i-1", "plain"], ["comments", "add", "i-1", "plain"]),
    # the text already has a flag, or a file
    (["create", f"--title={DASH_TITLE}"], ["create", f"--title={DASH_TITLE}"]),
    (
        ["comments", "add", "i-1", "-f", "body.md"],
        ["comments", "add", "i-1", "-f", "body.md"],
    ),
    (["create", "-f", "bulk.md"], ["create", "-f", "bulk.md"]),
    # a bare '--' already makes everything after it a positional
    (
        ["comments", "add", "i-1", "--json", "--", DASH_BODY],
        ["comments", "add", "i-1", "--json", "--", DASH_BODY],
    ),
    # an option this module's tables do not know lands in a slot, the shape
    # stops matching, and nothing is rewritten
    (["create", "--unknown", "v", DASH_TITLE], ["create", "--unknown", "v", DASH_TITLE]),
    (
        ["comments", "add", "--unknown", "i-1", DASH_BODY],
        ["comments", "add", "--unknown", "i-1", DASH_BODY],
    ),
    # other subcommands are not touched at all
    (["list", "--status", "open"], ["list", "--status", "open"]),
    (["comments", "list", "i-1"], ["comments", "list", "i-1"]),
]


@pytest.mark.parametrize("given,expected", MOVE_FORMS)
def test_positional_text_moves_to_its_flag_when_it_begins_with_a_dash(given, expected):
    assert cli_beads.flag_text_positionals(list(given)) == expected


def test_the_move_happens_in_plan_so_every_caller_gets_it(tmp_path):
    """Same reason as the binding above: ``run`` and ``Board.br`` both compose
    their argument list here, and the daemon appends ``--json`` after the
    caller's text — so the transformation has to survive a trailing option."""
    (cmd,) = cli_beads.plan(
        ["comments", "add", "i-1", DASH_BODY, "--json"],
        tmp_path / "r", "s689", db_exists=True, jsonl_exists=True,
    )
    assert cmd[5:] == ["comments", "add", "i-1", "--json", "--", DASH_BODY]


def test_a_flagged_value_is_bound_before_the_positional_move_reads_it():
    """The two rewrites run in one order and the second reads the first's
    result. ``--title "-x"`` is bound to ``--title=-x``, after which the move
    sees the text already has a flag and leaves the call alone — rather than
    reading ``-x`` as a positional and writing a second ``--title``."""
    (cmd,) = cli_beads.plan(
        ["create", "--title", "-x", "--type", "bug"],
        Path("r"), "s689", db_exists=True, jsonl_exists=True,
    )
    assert cmd[5:] == ["create", "--title=-x", "--type", "bug"]
    assert sum(token.startswith("--title") for token in cmd) == 1


def test_br_itself_takes_the_moved_form_and_stores_the_text_unchanged(fresh_board):
    """What the unit tests cannot claim: that the BINARY accepts the flag as
    an alternative to the positional, refuses the positional it was given, and
    stores the text byte for byte. Run against a throwaway board.

    Named for br (the binary when it was written); it runs ``BINARY``, which
    is ``bd`` since claunch-06xx6. Measured on bd 1.3.4: both refusals and
    both acceptances hold, in bd's own words -- see the assertion below.
    """
    import json
    import shutil as _shutil

    if _shutil.which(cli_beads.BINARY) is None:
        pytest.skip(f"{cli_beads.BINARY} is not installed on this machine")
    root = fresh_board
    db = str(root / ".beads" / "beads.db")

    def br(args, **kwargs):
        # ``encoding`` explicitly, for the same reason as the test above.
        return REAL_RUN([cli_beads.BINARY, "--db", db, *args], cwd=str(root),
                        capture_output=True, text=True, encoding="utf-8",
                        **kwargs)

    # ``init`` ran once for the module (``_initialized_board``); this is a copy.
    refused = br(["create", DASH_TITLE, "--type", "bug", "--priority", "3"])
    assert refused.returncode != 0
    # The words differ by backend, the behaviour does not. br 0.7.1 says
    # ``unexpected argument``; bd 1.3.4 says ``bad flag syntax`` for a value
    # with a space and ``looks like a flag (starts with '-')`` for a bare
    # ``---``. Both refuse, which is what the binding exists to avoid -- so
    # the assertion is on the refusal, not on whose words carry it.
    # (bd 1.3.4's wording for a UTF-8 dash-leading positional is
    # ``unknown shorthand flag: 'Ã'`` -- it reads the first byte as a short
    # flag. The refusal is the fact; the word carries it differently per
    # binary and per encoding, so only the refusal is asserted.)
    assert refused.returncode != 0, refused.stderr + refused.stdout

    moved = br(["create", f"--title={DASH_TITLE}", "--type", "bug",
                "--priority", "3", "--json"])
    assert moved.returncode == 0, moved.stderr
    created = json.loads(moved.stdout)
    assert created["title"] == DASH_TITLE

    refused = br(["comments", "add", created["id"], DASH_BODY])
    assert refused.returncode != 0

    # bd has no ``--message`` (measured: ``unknown flag: --message``); the
    # text goes behind ``--`` instead, which is what ``plan`` now composes.
    # ``--json`` must come BEFORE the ``--``: everything after it is text.
    moved = br(["comments", "add", created["id"], "--json", "--", DASH_BODY])
    assert moved.returncode == 0, moved.stderr
    # read it back the way bd lists comments -- ``bd comments <id>``, not
    # ``bd comments list <id>`` (that is rc=0 with an {"error"} body).
    listed = br(["comments", created["id"], "--json"])
    assert listed.returncode == 0, listed.stderr
    assert [c["text"] for c in json.loads(listed.stdout)] == [DASH_BODY]


def br_help_options(*subcommand):
    """Every option ``br`` lists for ``subcommand``, read off its ``--help``.

    Options occupy the head of their line and the description follows after
    two or more spaces, so the head is where the names are; a ``-`` inside
    the description text is not one.
    """
    import re

    out = REAL_RUN([cli_beads.BINARY, *subcommand, "--help"],
                   capture_output=True, text=True, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    names = set()
    for line in out.stdout.splitlines():
        if not re.match(r"^\s{2,}-", line):
            continue
        head = re.split(r"\s{2,}", line.strip())[0]
        names.update(re.findall(r"(?<![\w-])(--?[A-Za-z][\w-]*)", head))
    return names


def br_help_kinds(*subcommand):
    """``{name: "value"|"flag"}`` for every option ``--help`` lists.

    A value option carries its type after the name (``--title string``,
    ``-t, --type string``); a boolean's description follows the name directly
    (``--force``). Both spellings of an option answer the same.
    """
    import re

    out = REAL_RUN([cli_beads.BINARY, *subcommand, "--help"],
                   capture_output=True, text=True, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    kinds = {}
    for line in out.stdout.splitlines():
        if not re.match(r"^\s{2,}-", line):
            continue
        head = re.split(r"\s{2,}", line.strip())[0]
        names = re.findall(r"(?<![\w-])(--?[A-Za-z][\w-]*)", head)
        takes_value = bool(re.search(r"\s(?:strings?|ints?|uint|uint64|float|bool|duration)\w*$",
                                     head))
        for name in names:
            kinds[name] = "value" if takes_value else "flag"
    return kinds


def test_the_option_tables_match_the_installed_binary():
    """The tables are read off ``--help`` by hand, so they can go stale
    silently. This reads the help back from the INSTALLED BINARY -- the one
    ``BINARY`` names, which is ``bd`` since claunch-06xx6 -- and fails when it
    has an option for these two subcommands that the tables do not name.

    Only the direction that can rewrite a call wrongly is checked: an option
    the binary has and the tables lack, which ``_positional_slots`` would
    count as a positional. The other direction costs nothing — a name the
    tables keep after the binary drops it matches no token.

    Measured when this was widened for bd 1.3.4: ``bd create`` had 28 options
    the br-era tables did not name (22 value-taking, 6 boolean) and
    ``comments add`` had ``-a``. None of them broke text binding -- measured
    both ways -- but an unlisted value option leaves its value looking like a
    positional, which is the shape this table exists to prevent.
    """
    import shutil as _shutil

    if _shutil.which(cli_beads.BINARY) is None:
        pytest.skip(f"{cli_beads.BINARY} is not installed on this machine")

    for subcommand, known in (
        (("create",),
         set(cli_beads.CREATE_VALUE_OPTIONS) | set(cli_beads.CREATE_FLAGS)),
        (("comments", "add"),
         set(cli_beads.COMMENTS_ADD_VALUE_OPTIONS)
         | set(cli_beads.COMMENTS_ADD_FLAGS)),
    ):
        missing = br_help_options(*subcommand) - known
        assert not missing, (
            f"br {' '.join(subcommand)} has options the tables do not name: "
            f"{sorted(missing)}"
        )


# --------------------------------------------------------------------------- #
# br 0.7: the custom statuses are declared in the board's policy.yaml
# --------------------------------------------------------------------------- #
def test_the_custom_statuses_are_the_protocol_ones_br_does_not_know():
    assert cli_beads.CUSTOM_STATUSES == ("in_ready", "in_review")
    assert not set(cli_beads.CUSTOM_STATUSES) & set(cli_beads.BR_BUILTIN_STATUSES)


def test_a_board_with_no_policy_gets_one_declaring_them():
    import yaml

    text = cli_beads.policy_text(None)
    assert text.startswith(cli_beads.POLICY_HEADER)
    assert yaml.safe_load(text) == {"workflow": {"statuses": ["in_ready", "in_review"]}}


def test_a_policy_without_a_workflow_section_keeps_its_text():
    """The operator's file is appended to, not re-emitted: comments stay."""
    import yaml

    mine = "# ours\nclose_reason_min_length: 3  # keep\n"
    text = cli_beads.policy_text(mine)
    assert text.startswith(mine)
    assert yaml.safe_load(text)["workflow"]["statuses"] == ["in_ready", "in_review"]
    assert yaml.safe_load(text)["close_reason_min_length"] == 3


def test_a_declared_list_is_extended_and_nothing_else_moves():
    import yaml

    mine = "workflow:\n  strict: false\n  statuses: [rework, in_review]\n"
    doc = yaml.safe_load(cli_beads.policy_text(mine))
    assert doc["workflow"]["statuses"] == ["rework", "in_review", "in_ready"]
    assert doc["workflow"]["strict"] is False


@pytest.mark.parametrize("text", [
    "workflow:\n  statuses: [in_ready, in_review, rework]\n",
    ": : not yaml [\n",
    "- a list\n",
    "workflow: [not, a, mapping]\n",
    "workflow:\n  statuses: in_review\n",
])
def test_a_policy_that_is_complete_or_not_ours_to_fix_is_left_alone(text):
    assert cli_beads.policy_text(text) is None


def test_ensure_policy_writes_once_and_leaves_a_missing_board_alone(tmp_path):
    assert cli_beads.ensure_policy(tmp_path / "nowhere") is False
    assert not (tmp_path / "nowhere").exists()
    beads = tmp_path / ".beads"
    beads.mkdir()
    assert cli_beads.ensure_policy(beads) is True
    first = (beads / cli_beads.POLICY_NAME).read_text(encoding="utf-8")
    assert cli_beads.ensure_policy(beads) is False
    assert (beads / cli_beads.POLICY_NAME).read_text(encoding="utf-8") == first
    assert [p.name for p in beads.iterdir()] == [cli_beads.POLICY_NAME]


def test_br_itself_answers_a_custom_status_filter_once_it_is_declared(fresh_board):
    """The failure the declaration is for, against the real binary: a filter
    on a status no issue is in is refused until the board DECLARES the status.

    HOW it is declared changed with the backend, and this test follows the one
    that is running. br 0.7 reads ``.beads/policy.yaml``; bd 1.3.4 does not --
    measured: with ``policy.yaml`` written and listing ``in_review``,
    ``bd list --status in_review`` still exits 1 ``invalid status``, and only
    ``bd config set status.custom in_review`` makes it answer. ``BINARY`` is
    ``bd`` since claunch-06xx6, so the bd path is the one that runs; the br
    path is kept because the declaration helper still writes the file and a
    checkout pinning an older binary should still be measured.
    """
    import shutil as _shutil

    if _shutil.which(cli_beads.BINARY) is None:
        pytest.skip(f"{cli_beads.BINARY} is not installed on this machine")
    root = fresh_board
    db = str(root / ".beads" / "beads.db")

    def br(args):
        return REAL_RUN([cli_beads.BINARY, "--db", db, *args], cwd=str(root),
                        capture_output=True, text=True, encoding="utf-8")

    # ``init`` ran once for the module and its exit 0 is asserted there.
    ask = ["list", "--status", "open", "--status", "in_ready",
           "--status", "in_review", "--json"]
    before = br(ask)
    if cli_beads.BINARY == "bd":
        # bd's declaration -- the file is inert here (measured above).
        declared = br(["config", "set", "status.custom",
                       cli_beads.BD_STATUS_CUSTOM])
        assert declared.returncode == 0, declared.stdout + declared.stderr
        after = br(ask)
        assert after.returncode == 0, after.stdout + after.stderr
        assert before.returncode != 0, (
            "an undeclared custom status was accepted; the declaration this "
            "test is about would then prove nothing"
        )
        return
    assert cli_beads.ensure_policy(root / ".beads") is True
    after = br(ask)
    assert after.returncode == 0, after.stdout + after.stderr
    if before.returncode != 0:
        assert "unknown status" in before.stdout + before.stderr


def test_the_board_is_given_its_policy_before_the_callers_command(repo, fake_br):
    """A board made before br 0.7 has no policy; the first command through
    here declares the statuses, in the board's own .beads/."""
    beads = repo / ".beads"
    beads.mkdir()
    (beads / "beads.db").write_bytes(b"")
    assert cli_beads.run(["list", "--status", "in_review"], cwd=str(repo)) == 0
    assert (beads / cli_beads.POLICY_NAME).is_file()
    assert "in_review" in (beads / cli_beads.POLICY_NAME).read_text(encoding="utf-8")


def test_the_br_message_flag_is_gone_because_bd_has_none():
    """br 0.7.1 spelled ``--message`` as ``-m``; **bd has neither.**

    Measured on bd 1.3.4 (``bd comments add --help``): the only flags are
    ``-a/--author`` and ``-f/--file``. Running the old spelling:

        bd comments add <id> --message=x   -> rc=1  unknown flag: --message
        bd comments add <id> -m"- x"       -> rc=1  unknown shorthand flag: 'm'

    So ``-m`` is no longer in :data:`TEXT_OPTIONS` -- binding a value onto a
    flag the binary refuses just moves the refusal. A dash-leading body now
    reaches bd behind ``--``, which is the spelling that stores it.
    """
    # NOT bound -- there is no such flag to bind a value to.
    assert "--message" not in cli_beads.TEXT_OPTIONS
    assert "-m" not in cli_beads.TEXT_OPTIONS
    # But still a VALUE OPTION in the scan, and that part is deliberate:
    # dropping it would make ``-m`` scan as a positional and silently join
    # into the comment text. Kept, it stays a flag and bd refuses it.
    assert "-m" in cli_beads.COMMENTS_ADD_VALUE_OPTIONS
    assert "--message" in cli_beads.COMMENTS_ADD_VALUE_OPTIONS

    body = "- branch: x"
    passed = ["comments", "add", "x-1", "-m", body]
    assert cli_beads.bind_text_values(list(passed)) == passed, (
        "a value must not be bound onto a flag bd does not have"
    )
    assert cli_beads.flag_text_positionals(list(passed)) == passed, (
        "and -m's value must not be pulled out of it into the body either"
    )

    # A body that opens with '-' with no such flag DOES move, onto ``--``.
    assert cli_beads.flag_text_positionals(
        ["comments", "add", "x-1", body]
    ) == ["comments", "add", "x-1", "--", body]
    # and a call already using ``--`` is left alone
    already = ["comments", "add", "x-1", "--", body]
    assert cli_beads.flag_text_positionals(list(already)) == already


@pytest.mark.parametrize("flag", ["--body-file", "--description-file"])
def test_a_file_flag_bd_does_not_have_is_left_for_bd_to_refuse(flag):
    """``bd create`` takes these two; ``bd comments add`` does not
    (claunch-dwstn).

    Measured on bd 1.3.4: ``bd comments add --help`` offers ``-a/--author``
    and ``-f/--file`` only, and ``bd comments add <id> --body-file x`` exits
    1 ``unknown flag: --body-file``.

    Missing from :data:`COMMENTS_ADD_VALUE_OPTIONS`, the flag and its path
    were two positionals in the shape :func:`flag_text_positionals` rewrites,
    so the call reached bd as ``... -- --body-file x``: exit 0, the flag and
    path stored AS the comment text, the file never read. 37 comments landed
    that way before anyone noticed. Listed as a VALUE option, the path is the
    flag's value, the shape stops matching, and bd gets the call as written.
    """
    assert flag in cli_beads.COMMENTS_ADD_VALUE_OPTIONS
    # A value option, not text: there is no such flag to bind a value onto.
    assert flag not in cli_beads.TEXT_OPTIONS

    given = ["comments", "add", "x-1", flag, "body.md"]
    assert cli_beads.bind_text_values(list(given)) == given
    assert cli_beads.flag_text_positionals(list(given)) == given, (
        "the flag's path must stay its value, not become the comment body"
    )
    # The scan reads the id as the one positional; the path is the VALUE.
    assert cli_beads._positional_slots(
        given[2:], cli_beads.COMMENTS_ADD_VALUE_OPTIONS, cli_beads.COMMENTS_ADD_FLAGS
    ) == [0]
    # A dash-leading body in the same call still moves, behind ``--``.
    assert cli_beads.flag_text_positionals(
        ["comments", "add", "x-1", flag, "body.md", "- branch: x"]
    ) == ["comments", "add", "x-1", flag, "body.md", "--", "- branch: x"]


@pytest.mark.parametrize("flag", ["--body-file", "--description-file"])
def test_bd_refuses_the_file_flag_and_the_refusal_reaches_the_caller(
    repo, monkeypatch, flag
):
    """End to end: the caller's words reach bd untouched, and bd's own
    refusal is what the caller gets back.

    The last command's output is not captured, so ``unknown flag:
    --body-file`` is printed by bd itself; ``run`` only returns its code. A
    rewrite here would turn that refusal into a stored comment (see the test
    above), so the argv is asserted word for word.
    """
    beads = repo / ".beads"
    beads.mkdir()
    (beads / "beads.db").write_bytes(b"")
    seen = []

    def run(cmd, **kwargs):
        if cmd and cmd[0] == "git":
            return REAL_RUN(cmd, **kwargs)
        seen.append(list(cmd))
        return type("Done", (), {
            "returncode": 1, "stdout": "", "stderr": f"unknown flag: {flag}"})()

    monkeypatch.setattr(cli_beads.subprocess, "run", run)
    monkeypatch.setattr(cli_beads.shutil, "which", lambda name: r"C:\bin\bd.exe")
    args = ["comments", "add", "x-1", flag, "body.md"]
    assert cli_beads.run(list(args), cwd=str(repo)) == 1
    (launch,) = seen
    assert launch[0] == cli_beads.BINARY
    assert launch[-len(args):] == args, (
        "the flag and its path must reach bd as the caller wrote them"
    )


# --------------------------------------------------------------------------- #
# every option ``bd create`` has and ``bd comments add`` does not
#
# ``--body-file`` was the first of these to be found in the wild; it is one of
# 60. Each of them, unlisted, reads as body text: ``comments add <id> --name v``
# has the shape ``flag_text_positionals`` rewrites, so the call reaches bd as
# ``... -- --name v`` and exit 0 stores the flag and its value AS the comment.
# The tables now carry them all, computed from the create tables so a bd option
# added there arrives here without anyone remembering this file (claunch-dwstn).
# --------------------------------------------------------------------------- #
def test_the_comments_add_tables_carry_every_create_only_option():
    """The invariant, in the direction that rewrites a call.

    ``comments add`` has none of these names, so ``comments add <id> --name v``
    is a call bd refuses. The only wrong answer is to read ``--name v`` as the
    comment body and report success -- which is what the tables did for 60
    names before this was computed (37 comments were lost to one of them).
    """
    create = set(cli_beads.CREATE_VALUE_OPTIONS) | set(cli_beads.CREATE_FLAGS)
    carried = (set(cli_beads.COMMENTS_ADD_VALUE_OPTIONS)
               | set(cli_beads.COMMENTS_ADD_FLAGS))
    missing = create - carried - set(cli_beads.COMMENTS_ADD_EXCEPTIONS)
    assert not missing, (
        f"bd create options the comments-add tables do not carry: {sorted(missing)}")
    # An exception is a decision, so it carries its reason.
    for name, reason in cli_beads.COMMENTS_ADD_EXCEPTIONS.items():
        assert reason and reason.strip(), f"{name} is excepted without a reason"
    # A name in both classes spends the wrong number of tokens, so the tables
    # must stay disjoint.
    assert not (set(cli_beads.COMMENTS_ADD_VALUE_OPTIONS)
                & set(cli_beads.COMMENTS_ADD_FLAGS))


def test_every_create_only_option_keeps_the_class_bd_gives_it():
    """The class decides how many tokens the scan spends, so it is re-derived
    from the binary rather than trusted: a boolean listed as a value option
    eats the next word (usually the issue id), and a value option listed as a
    boolean leaves its value looking like body text.

    ``bd create --help`` answers for every name the installed binary still has
    (``--title string`` is a value, ``--force`` alone is a boolean); a name
    only the br-era table knows keeps that table's class.
    """
    import shutil as _shutil

    if _shutil.which(cli_beads.BINARY) is None:
        pytest.skip(f"{cli_beads.BINARY} is not installed on this machine")
    kinds = br_help_kinds("create")
    for name in cli_beads.CREATE_ONLY_VALUE_OPTIONS + cli_beads.CREATE_ONLY_FLAGS:
        expected = kinds.get(name)
        if expected is None:  # a br-era name bd dropped: the table is the record
            expected = "value" if name in cli_beads.CREATE_VALUE_OPTIONS else "flag"
        in_value = name in cli_beads.COMMENTS_ADD_VALUE_OPTIONS
        assert in_value == (expected == "value"), (
            f"{name}: bd create calls it a {expected}; comments add scans it "
            f"as a {'value option' if in_value else 'flag'}")


def test_a_boolean_create_only_name_does_not_swallow_the_issue_id():
    """``--force`` is boolean on ``bd create`` and unknown to ``comments add``.

    Scanned as a value option it would take the issue id for its value
    (``comments add --force x-1``), and the id would stop being the first
    positional -- the shape that protects the body move. Listed as a flag, it
    spends one token and the id stays. The call still fails; it fails at bd,
    on the flag, with the id where bd expects it.
    """
    rest = ["--force", "x-1", "- body"]
    slots = cli_beads._positional_slots(
        rest, cli_beads.COMMENTS_ADD_VALUE_OPTIONS, cli_beads.COMMENTS_ADD_FLAGS)
    assert rest[slots[0]] == "x-1"
    assert cli_beads.flag_text_positionals(["comments", "add", *rest]) == [
        "comments", "add", "--force", "x-1", "--", "- body"]
    # The id-first shape is left exactly as written: the flag spends one token,
    # the id is the only positional, and there is no text to move.
    id_first = ["comments", "add", "x-1", "--force"]
    assert cli_beads._positional_slots(
        id_first[2:], cli_beads.COMMENTS_ADD_VALUE_OPTIONS,
        cli_beads.COMMENTS_ADD_FLAGS) == [0]
    assert cli_beads.flag_text_positionals(list(id_first)) == id_first


@pytest.mark.parametrize("args", [
    ["comments", "add", "x-1", "--design-file", "d.md"],
    ["comments", "add", "x-1", "--notes", "n"],
    ["comments", "add", "--force", "x-1", "body text"],
])
def test_a_create_only_option_reaches_bd_as_written(repo, monkeypatch, args):
    """End to end for names other than the file flags: bd refuses them and the
    refusal is the answer, with the caller's words intact."""
    beads = repo / ".beads"
    beads.mkdir()
    (beads / "beads.db").write_bytes(b"")
    seen = []

    def run(cmd, **kwargs):
        if cmd and cmd[0] == "git":
            return REAL_RUN(cmd, **kwargs)
        seen.append(list(cmd))
        return type("Done", (), {
            "returncode": 1, "stdout": "", "stderr": "unknown flag"})()

    monkeypatch.setattr(cli_beads.subprocess, "run", run)
    monkeypatch.setattr(cli_beads.shutil, "which", lambda name: r"C:\bin\bd.exe")
    assert cli_beads.run(list(args), cwd=str(repo)) == 1
    (launch,) = seen
    assert launch[-len(args):] == args


# --------------------------------------------------------------------------- #
# a positional that begins with '--' is refused, not stored
#
# The tables above carry every name ``bd create`` knows, so those reach bd and
# are refused there. What no table can carry is a name no table knows -- a
# misspelling (``--descripton``), or one bd never had (``--text``, ``-F``).
# Those still arrive as a text slot, and moving one stores it: ``comments add
# <id> -- --text hi`` is one comment whose body is ``--text hi``.
#
# Measured on this board's comments (``.beads/issues.jsonl``, 3,197 issues with
# comments): 71 bodies begin with ``--`` and EVERY one is a flag name --
# ``--body`` 42, ``--body-file`` 14, ``--text`` 14, ``--text-file`` 1 -- with no
# legitimate body among them, while the ordinary dash-leading body is
# ``- branch: x`` (one dash; 37 of those). So the cost of refusing here was
# zero on this board, and the refusal replaces a silent loss (claunch-dwstn).
# --------------------------------------------------------------------------- #
def test_a_positional_that_begins_with_two_dashes_is_refused_with_the_way_out():
    with pytest.raises(cli_beads.BeadsError) as excinfo:
        cli_beads.flag_text_positionals(["comments", "add", "x-1", "--text", "hi"])
    message = str(excinfo.value)
    assert "--text" in message
    # Both spellings that work are named: the caller has just learned that the
    # shape they used does not, and this refusal is the first thing they read.
    assert "'--'" in message and "-f <file>" in message


def test_create_still_moves_a_two_dash_title_onto_its_flag():
    """``create``'s destination is ``--title=``, where a ``--``-leading text is
    a plain value that bd stores -- the refusal is ``comments add``'s alone."""
    given = ["create", "--type", "task", "--007"]
    assert cli_beads.flag_text_positionals(list(given)) == [
        "create", "--type", "task", "--title=--007"]


def test_the_separator_is_the_escape_hatch():
    """``--`` says where the text begins, so it is left exactly as written --
    and :func:`plan` passes it through untouched."""
    call = ["comments", "add", "x-1", "--", "--body x"]
    assert cli_beads.flag_text_positionals(list(call)) == call
    (cmd,) = cli_beads.plan(list(call), Path("r"), None, True, True)
    assert cmd[-3:] == ["x-1", "--", "--body x"]


def test_bd_stores_a_two_dash_body_behind_the_separator(fresh_board):
    """The escape hatch, against the real binary: behind ``--`` the text is the
    comment, flag-looking or not."""
    import json
    import shutil as _shutil

    if _shutil.which(cli_beads.BINARY) is None:
        pytest.skip(f"{cli_beads.BINARY} is not installed on this machine")
    root = fresh_board
    db = str(root / ".beads" / "beads.db")

    def br(args):
        return REAL_RUN([cli_beads.BINARY, "--db", db, *args], cwd=str(root),
                        capture_output=True, text=True, encoding="utf-8")

    created = json.loads(br(["create", "a title", "--json"]).stdout)
    body = "--body 한 줄"
    added = br(["comments", "add", created["id"], "--json", "--", body])
    assert added.returncode == 0, added.stderr
    listed = br(["comments", created["id"], "--json"])
    assert [c["text"] for c in json.loads(listed.stdout)] == [body]


def test_the_refusal_reaches_the_caller_as_exit_2(repo, monkeypatch, capsys):
    """``BeadsError`` is what the command turns into exit 2, so the way out is
    on the terminal rather than in a traceback."""
    beads = repo / ".beads"
    beads.mkdir()
    (beads / "beads.db").write_bytes(b"")
    monkeypatch.setattr(cli_beads.shutil, "which", lambda name: r"C:\bin\bd.exe")
    ns = type("NS", (), {
        "args": ["comments", "add", "x-1", "--text", "hello"],
        "board_cwd": str(repo),
    })()
    assert cli_beads._cmd(ns) == 2
    err = capsys.readouterr().err
    assert "--text" in err
    assert "'--'" in err and "-f <file>" in err


# --------------------------------------------------------------------------- #
# br 0.7's engine writes files beside the database
# --------------------------------------------------------------------------- #
def test_the_gitignore_gains_only_the_missing_lines_once():
    old = "# Database\n*.db\n*.db-wal\n*-fsqlite-ns-use\n"
    text = cli_beads.gitignore_text(old)
    assert text.startswith(old)
    lines = text.splitlines()
    for pattern, _ in cli_beads.GITIGNORE_LINES:
        assert lines.count(pattern) == 1, pattern
    assert cli_beads.gitignore_text(text) is None
    assert cli_beads.gitignore_text(None).splitlines()[0].startswith("# br 0.7+")


def test_the_repositorys_own_board_ignores_what_br_0_7_writes():
    """The tracked .beads/.gitignore of this repository, read by git itself:
    the engine's files stay out of 'git status', the policy stays in."""
    root = Path(__file__).resolve().parents[1]
    if not (root / ".beads" / ".gitignore").is_file():
        pytest.skip("no tracked board in this checkout")
    names = [
        "beads.db-fsqlite-ns-gate", "beads.db-fsqlite-ns-use",
        "beads.db-wal-cert", "beads.db-wal-cert-head",
        "beads.db.fsqlite-migration-state", ".br-wal-index-x/prepared.json",
    ]
    for name in names:
        done = REAL_RUN(["git", "check-ignore", "-q", f".beads/{name}"], cwd=str(root))
        assert done.returncode == 0, name
    kept = REAL_RUN(["git", "check-ignore", "-q", ".beads/policy.yaml"], cwd=str(root))
    assert kept.returncode == 1


def test_a_moved_database_takes_the_engines_sidecars_with_it(tmp_path):
    src = tmp_path / "stage" / "beads.db"
    src.parent.mkdir()
    for suffix in ("",) + cli_beads.DB_SIDECARS:
        Path(str(src) + suffix).write_text(suffix or "db", encoding="utf-8")
    dst = tmp_path / "boards" / "alpha.db"
    dst.parent.mkdir()
    cli_beads.move_db(str(src), str(dst))
    assert list(src.parent.iterdir()) == []
    for suffix in cli_beads.DB_SIDECARS:
        assert Path(str(dst) + suffix).read_text(encoding="utf-8") == suffix


def test_init_with_a_workspace_refuses_before_the_installed_binary_runs(
    tmp_path, monkeypatch, capsys
):
    """End to end against the installed binary: a flagless ``claunch beads
    init --workspace`` on a registered workspace with no board leaves NO
    board, and says which command to run.

    **What this test used to be.** It built a real board here and checked
    that it answered a filter on each custom status, with the engine's files
    git-ignored and a second run changing nothing. That path now needs
    ``--shared-server``, and on this machine ``bd init --shared-server``
    pins port 3308 for the whole box -- which is why the task forbids
    running it (claunch-w7s0y). So the board-building half moved to
    ``tests/test_beads_db.py`` (``fake_br``, argv only) and the half that
    stays here is the part only the real CLI can show: the refusal happens
    with a real installed ``bd`` present, and nothing is written.

    The "no board" assertion is the load-bearing one. A version that
    reported the missing flag after spawning ``bd init`` would leave exactly
    the embedded board this refuses to create, and a raised exception alone
    would not show it.
    """
    import shutil as _shutil

    if _shutil.which(cli_beads.BINARY) is None:
        pytest.skip(f"{cli_beads.BINARY} is not installed on this machine")
    root = tmp_path / "trees" / "alpha"
    root.mkdir(parents=True)
    git("init", "-q", cwd=root)
    row = workspaces.Workspace(name="alpha", path=str(root))
    monkeypatch.setattr(workspaces, "list_all", lambda doc=None: [row])
    monkeypatch.setattr(workspaces, "get", lambda name, doc=None: row if name == "alpha" else None)
    monkeypatch.setattr(workspaces, "owning", lambda path, doc=None: row)

    with pytest.raises(cli_beads.BeadsError) as caught:
        cli_beads.run(["init", "--workspace", "alpha"], cwd=str(root))
    assert "claunch beads init --workspace alpha --shared-server" in str(
        caught.value)
    beads = root / ".beads"
    assert not (beads / "beads.db").exists(), "a board was made anyway"
    assert not (beads / cli_beads.POLICY_NAME).exists()
    # And the refusal is not a parse accident: the flag makes it past the
    # parser, which is where it used to be refused as an unknown leftover.
    # (Stopped at the board call itself -- --shared-server would pin 3308.)
    seen = []

    def stop_at_the_board(argv, cwd):
        seen.append(list(argv))
        raise cli_beads.BeadsError("stopped before the binary")

    monkeypatch.setattr(cli_beads, "_subprocess_runner", stop_at_the_board)
    with pytest.raises(cli_beads.BeadsError, match="stopped before the binary"):
        cli_beads.run(["init", "--workspace", "alpha", "--shared-server"],
                      cwd=str(root))
    assert seen and "--shared-server" in seen[0], seen
