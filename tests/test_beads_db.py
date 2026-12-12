"""One board per workspace, and where each board's database is.

The board used to be derived from one rule — the repository root of the
caller's directory — so a registered workspace that was not its own git
checkout had no board, a workspace with no ``.beads/`` had none either, and
everything the dashboard filed went to the daemon's own directory. These
tests pin the three parts of the replacement: the registry
(:mod:`claude_launcher.beads_db`), the resolution order
(:func:`claude_launcher.cli_beads.resolve`), and what the two of them make
``br`` do.

``br`` never runs here: :func:`claude_launcher.cli_beads.plan` is pure and
answers the argv, which is the whole of what this change alters about the
commands.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from claude_launcher import beads_db, cli_beads, store, workspaces


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """Two registered workspaces, one of them inside the other.

    ``inner`` is the case the old rule could not express: a workspace
    registered under another checkout, which git would hand the outer
    repository's board.
    """
    outer = tmp_path / "trees" / "outer"
    inner = outer / "sub" / "inner"
    inner.mkdir(parents=True)
    rows = {
        "outer": workspaces.Workspace(name="outer", path=str(outer)),
        "inner": workspaces.Workspace(name="inner", path=str(inner)),
    }
    monkeypatch.setattr(workspaces, "list_all", lambda doc=None: list(rows.values()))
    monkeypatch.setattr(workspaces, "get", lambda name, doc=None: rows.get(name))

    def owning(path, doc=None):
        best = None
        here = os.path.normcase(os.path.abspath(str(path)))
        for row in rows.values():
            root = os.path.normcase(os.path.abspath(row.path))
            if here == root or here.startswith(root + os.sep):
                if best is None or len(root) > len(os.path.normcase(best.path)):
                    best = row
        return best

    monkeypatch.setattr(workspaces, "owning", owning)
    monkeypatch.setattr(cli_beads.workspaces, "owning", owning)
    return rows


# --------------------------------------------------------------------------- #
# the default path
# --------------------------------------------------------------------------- #
def test_a_workspace_board_is_the_database_under_it(ws):
    ref = beads_db.workspace_ref(ws["outer"])
    assert ref.name == "outer"
    assert Path(ref.db) == Path(ws["outer"].path) / ".beads" / "beads.db"
    assert Path(ref.root) == Path(ws["outer"].path)
    assert ref.configured is False


def test_a_workspace_inside_another_gets_its_own_board(ws):
    """The case the git rule could not express: both workspaces are in one
    checkout, and each files on its own database."""
    outer = beads_db.workspace_ref(ws["outer"])
    inner = beads_db.workspace_ref(ws["inner"])
    assert outer.db != inner.db


# --------------------------------------------------------------------------- #
# the override, and what it refuses
# --------------------------------------------------------------------------- #
def test_a_stored_path_is_what_the_board_reads(ws, tmp_path):
    elsewhere = tmp_path / "boards"
    elsewhere.mkdir()
    target = elsewhere / "inner.db"
    beads_db.set_db("inner", str(target))
    ref = beads_db.workspace_ref(ws["inner"])
    assert Path(ref.db) == target
    assert ref.configured is True
    # A database outside a .beads/ stands alone: its own directory is where
    # br runs, not the workspace it was set for.
    assert Path(ref.root) == elsewhere


def test_clearing_the_path_puts_the_board_back_on_its_default(ws, tmp_path):
    target = tmp_path / "x.db"
    beads_db.set_db("outer", str(target))
    assert beads_db.clear_db("outer") is True
    ref = beads_db.workspace_ref(ws["outer"])
    assert Path(ref.db) == Path(ws["outer"].path) / ".beads" / "beads.db"
    assert ref.configured is False


# Absolute on whichever platform runs this (C:\ on Windows, / elsewhere): a
# drive-letter path is relative on POSIX and would be refused for that before
# its suffix was read.
_ROOT = Path(os.path.abspath(os.sep))


@pytest.mark.parametrize(
    "bad, says",
    [
        ("", "needs a path"),
        ("boards/x.db", "absolute"),
        (str(_ROOT / "boards"), "does not end in"),
        (str(_ROOT / "boards" / "x.sqlite"), "does not end in"),
    ],
)
def test_a_path_that_is_not_a_db_file_is_refused(bad, says):
    with pytest.raises(beads_db.BoardPathError, match=says):
        beads_db.check_path(bad)


def test_a_directory_typed_where_the_file_goes_is_refused(tmp_path):
    """The mistake the .db suffix exists to catch, in the one shape the
    suffix check alone would let through: an existing directory named .db."""
    d = tmp_path / "looks-like.db"
    d.mkdir()
    with pytest.raises(beads_db.BoardPathError, match="is a directory"):
        beads_db.check_path(str(d))


def test_a_parent_that_is_not_there_is_refused_now_not_at_the_next_read(tmp_path):
    with pytest.raises(beads_db.BoardPathError, match="no such directory"):
        beads_db.check_path(str(tmp_path / "nope" / "x.db"))


def test_a_path_that_has_no_file_yet_is_accepted(tmp_path):
    """The board is made on first use, so a path with nothing at it is a
    normal state rather than an error."""
    assert beads_db.check_path(str(tmp_path / "new.db")) == str(tmp_path / "new.db")


# --------------------------------------------------------------------------- #
# the retired default board (claunch-58gv7)
# --------------------------------------------------------------------------- #
RETIRED = beads_db.RETIRED_DEFAULT_BOARD


def _pin(db, serve=None):
    """An older build's config: the retired pin, and its serve entry."""
    def _mutate(doc):
        block = doc.setdefault(beads_db.SECTION, {})
        block.setdefault(beads_db.BOARDS_KEY, {})[RETIRED] = str(db)
        if serve:
            block.setdefault(beads_db.BD_SERVE_KEY, {})[RETIRED] = serve

    store.update(_mutate)


def test_nothing_pins_the_retired_board_any_more():
    """``ensure_default`` and the helpers that picked its root are gone, so no
    caller can write the pin again."""
    for gone in ("ensure_default", "pick_default_root", "default_ref",
                 "source_checkout", "DEFAULT_BOARD"):
        assert not hasattr(beads_db, gone), gone


def test_the_listing_has_no_default_row_even_with_a_fallback_root(tmp_path, ws):
    """The root the daemon is started from used to draw a ``kind=default``
    row. It draws nothing now, whether or not a database sits there."""
    root = tmp_path / "daemon-repo"
    (root / ".beads").mkdir(parents=True)
    (root / ".beads" / "beads.db").write_bytes(b"")
    rows = beads_db.listing(root)
    assert [r["board"] for r in rows] == ["outer", "inner"]
    assert not any(r["kind"] == "default" for r in rows)


def test_an_old_pin_draws_no_row_and_no_alias(ws):
    """The transition state: a config an older build wrote, read by this one
    before the startup migration has run. No row, so nothing can serve it
    under the second name, and the workspace row names no peer."""
    _pin(beads_db.default_db_for(Path(ws["outer"].path)), "http://127.0.0.1:1")
    rows = {r["board"]: r for r in beads_db.listing(None)}
    assert RETIRED not in rows
    assert rows["outer"]["shared_with"] == []


def test_two_boards_on_one_file_are_named_to_each_other(tmp_path, ws):
    """A mistake, so the row says it rather than the page having to work it
    out."""
    outer_db = beads_db.default_db_for(Path(ws["outer"].path))
    outer_db.parent.mkdir(parents=True)
    beads_db.set_db("inner", str(outer_db))
    rows = {row["board"]: row for row in beads_db.listing(None)}
    assert rows["inner"]["shared_with"] == ["outer"]
    assert rows["outer"]["shared_with"] == ["inner"]


def test_retiring_a_pin_on_a_workspaces_board_removes_both_keys(ws):
    db = beads_db.default_db_for(Path(ws["outer"].path))
    _pin(db, "http://127.0.0.1:45035")
    got = beads_db.retire_default_pin()
    assert got["ran"] is True
    assert got["matched"] == "outer"
    assert sorted(got["removed"]) == [f"{beads_db.BD_SERVE_KEY}.{RETIRED}",
                                      f"{beads_db.BOARDS_KEY}.{RETIRED}"]
    assert beads_db.configured(RETIRED) is None
    assert RETIRED not in beads_db.bd_serve_all()
    # Later boots change nothing.
    assert beads_db.retire_default_pin()["ran"] is False


def test_retiring_matches_a_workspace_whose_board_is_overridden(tmp_path, ws):
    """``same_path`` against the workspace's EFFECTIVE database, not its
    directory: an override elsewhere is still that workspace's board."""
    moved = tmp_path / "elsewhere" / "inner.db"
    moved.parent.mkdir(parents=True)
    beads_db.set_db("inner", str(moved))
    _pin(moved)
    got = beads_db.retire_default_pin()
    assert got["matched"] == "inner"
    assert beads_db.configured(RETIRED) is None
    assert beads_db.configured("inner") == str(moved)


def test_a_pin_naming_no_workspaces_board_is_kept_and_warned(tmp_path, ws, caplog):
    lone = tmp_path / "lone" / ".beads" / "beads.db"
    lone.parent.mkdir(parents=True)
    _pin(lone, "http://127.0.0.1:9")
    with caplog.at_level("WARNING", logger="claude_launcher.beads_db"):
        got = beads_db.retire_default_pin()
    assert got["ran"] is True and got["matched"] is None
    assert got["removed"] == []
    assert got["kept"] == {f"{beads_db.BOARDS_KEY}.{RETIRED}": str(lone),
                           f"{beads_db.BD_SERVE_KEY}.{RETIRED}": "http://127.0.0.1:9"}
    assert beads_db.configured(RETIRED) == str(lone)
    assert beads_db.bd_serve_all()[RETIRED] == "http://127.0.0.1:9"
    assert any("kept the retired" in r.getMessage() for r in caplog.records)


def test_a_serve_entry_with_no_pin_is_dropped(ws):
    store.update(lambda doc: doc.__setitem__(
        beads_db.SECTION, {beads_db.BD_SERVE_KEY: {
            RETIRED: "http://127.0.0.1:1", "outer": "http://127.0.0.1:2"}}))
    got = beads_db.retire_default_pin()
    assert got["removed"] == [f"{beads_db.BD_SERVE_KEY}.{RETIRED}"]
    assert beads_db.bd_serve_all() == {"outer": "http://127.0.0.1:2"}


def test_retiring_leaves_every_other_board_key_alone(tmp_path, ws):
    db = beads_db.default_db_for(Path(ws["outer"].path))
    beads_db.set_db("inner", str(tmp_path / "i.db"))
    store.update(lambda doc: doc[beads_db.SECTION].__setitem__(
        beads_db.REMOTE_KEY, {"far": "host-b"}))
    store.update(lambda doc: doc[beads_db.SECTION][beads_db.BOARDS_KEY]
                 .__setitem__(RETIRED, str(db)))
    beads_db.retire_default_pin()
    assert beads_db.all_configured() == {"inner": str(tmp_path / "i.db")}
    assert beads_db.all_remote() == {"far": "host-b"}


# --------------------------------------------------------------------------- #
# resolution order
# --------------------------------------------------------------------------- #
def test_the_workspace_wins_over_the_checkout_it_sits_in(ws, monkeypatch):
    """A worktree of the outer repository would resolve to the outer root
    through git. The inner workspace is registered, so it is answered first
    and files on its own board."""
    monkeypatch.setattr(cli_beads, "repo_root", lambda cwd=None: Path(ws["outer"].path))
    ref = cli_beads.resolve(str(Path(ws["inner"].path) / "deep" / "dir"))
    assert ref.name == "inner"


def test_a_checkout_nobody_registered_keeps_the_board_it_holds(tmp_path, ws, monkeypatch):
    plain = tmp_path / "plain"
    (plain / ".beads").mkdir(parents=True)
    (plain / ".beads" / "beads.db").write_bytes(b"")
    monkeypatch.setattr(cli_beads, "repo_root", lambda cwd=None: plain)
    ref = cli_beads.resolve(str(plain))
    assert ref.name == "plain"
    assert Path(ref.db) == plain / ".beads" / "beads.db"


def test_a_directory_in_no_workspace_and_no_checkout_has_no_board(
    tmp_path, ws, monkeypatch
):
    """The fixed disposition for an unregistered directory (claunch-58gv7):
    no board. ``inbox`` is NOT a fallback -- a scratch directory, a test's
    temporary tree or an unrelated project must not file into it -- and the
    retired pin, still in an un-migrated config, claims nothing either, even
    for a directory inside the root it was pinned to."""
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    _pin(beads_db.default_db_for(pinned))
    (beads_db.inbox_root() / ".beads").mkdir(parents=True)
    beads_db.set_db(beads_db.INBOX_BOARD,
                    str(beads_db.inbox_root() / ".beads" / "beads.db"))
    monkeypatch.setattr(cli_beads, "repo_root", lambda cwd=None: None)
    assert cli_beads.resolve(str(pinned / "sub" / "deeper")) is None
    assert cli_beads.resolve(str(tmp_path / "nowhere")) is None
    assert cli_beads.resolve(str(beads_db.inbox_root())) is None


def test_ref_for_root_ignores_an_old_pin(tmp_path, ws):
    """``ref_for_root`` used to answer the pinned board for its own root; it
    answers the plain repository rule now, like ``resolve`` would."""
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    _pin(beads_db.default_db_for(pinned))
    ref = beads_db.ref_for_root(pinned)
    assert ref.name == "pinned"
    assert ref.configured is False


def test_ref_for_root_agrees_with_resolve(ws, monkeypatch):
    """The two answer the same question from different ends — a directory,
    and a root the daemon already holds. A disagreement would have the daemon
    caching one board's listing under another board's key."""
    monkeypatch.setattr(cli_beads, "repo_root", lambda cwd=None: Path(ws["outer"].path))
    for name, row in ws.items():
        ref = cli_beads.resolve(row.path)
        again = beads_db.ref_for_root(Path(ref.root))
        assert (again.name, again.db) == (ref.name, ref.db), name


# --------------------------------------------------------------------------- #
# what br is told
# --------------------------------------------------------------------------- #
def test_the_stored_path_is_the_one_every_command_names(ws, tmp_path):
    target = tmp_path / "moved.db"
    beads_db.set_db("outer", str(target))
    (cmd,) = cli_beads.plan(
        ["list", "--json"], Path(ws["outer"].path), None,
        db_exists=True, jsonl_exists=True,
    )
    assert cmd[:3] == ["bd", "--db", str(target)]


def test_a_vouched_board_is_initialised_where_its_own_path_names_it(ws):
    """``bd init`` writes ``embeddeddolt`` beside the ``--db`` it is given,
    so the board's own path is in the argv and nothing has to be moved. The
    prefix is the board's name, so the ids it mints read as that workspace's.

    Measured on bd 1.3.4: ``bd --db <root>/.beads/beads.db init --prefix da``
    exits 0 and leaves ``<root>/.beads/embeddeddolt`` -- the same directory a
    plain ``bd init`` makes. (``br`` 0.2.14 ignored ``--db`` outright, which
    is what the move and the staging directory used to be for.)"""
    ref = beads_db.workspace_ref(ws["inner"])
    plan_ = cli_beads.init_plan(ref)
    assert plan_.argv == [
        "bd", "--db", ref.db, "init", "--prefix", "inner", "--shared-server"]
    assert Path(plan_.cwd) == Path(ws["inner"].path)


def test_a_relocated_board_is_initialised_at_the_path_it_is_set_to(ws, tmp_path):
    """A board pointed elsewhere in the settings is initialised there, with
    its own path in the argv. Nothing is moved afterwards.

    Measured: ``bd --db <elsewhere>/inner.db init --prefix rc`` from the
    repository root exits 0 and leaves ``<elsewhere>/embeddeddolt`` -- which
    is exactly ``BoardRef.dolt_dir()``, so the board then reads as present."""
    elsewhere = tmp_path / "boards"
    elsewhere.mkdir()
    beads_db.set_db("inner", str(elsewhere / "inner.db"))
    ref = beads_db.workspace_ref(ws["inner"])
    plan_ = cli_beads.init_plan(ref)
    assert Path(plan_.cwd) == elsewhere
    assert plan_.argv == [
        "bd", "--db", ref.db, "init", "--prefix", "inner", "--shared-server"]
    assert Path(ref.dolt_dir()) == elsewhere / "embeddeddolt"


def test_a_board_that_is_already_on_disk_is_not_created_again(ws, tmp_path):
    """``bd init`` refuses an existing board rather than overwriting it, so
    ``create_board`` must not spend the call. Both layouts count as present:
    Dolt's ``embeddeddolt`` directory (which has no ``beads.db`` file at all)
    and a br-era ``beads.db``.

    This is the one judgement that matters -- reading only the file made
    every Dolt board look absent, and "absent" is the branch that creates
    one."""
    root = Path(ws["outer"].path)
    beads = root / ".beads"
    beads.mkdir(parents=True)
    (beads / "embeddeddolt").mkdir()
    ref = beads_db.workspace_ref(ws["outer"])
    assert ref.exists() is True

    seen = []
    cli_beads.create_board(ref, lambda argv, cwd: (seen.append(argv), (0, "", ""))[1])
    assert seen == [], seen

    # And with the br-era layout, whose file is named by the board's path.
    (beads / "embeddeddolt").rmdir()
    (beads / "beads.db").write_bytes(b"br era")
    seen.clear()
    cli_beads.create_board(ref, lambda argv, cwd: (seen.append(argv), (0, "", ""))[1])
    assert seen == [], seen


def test_creating_a_board_runs_the_init_where_the_board_lives(ws, tmp_path):
    """The filesystem half, with a runner standing in for ``bd``: the init
    runs in the board's own directory and nothing is moved afterwards.

    Measured on bd 1.3.4: ``bd init`` writes ``embeddeddolt`` beside the
    ``--db`` it was given, so a relocated board needs no move step. The dirs
    the board needs are made before the call, and a runner that writes on
    every invocation must not be able to invent a second board -- the
    declaration calls after the init name the same ``--db``.
    """
    elsewhere = tmp_path / "boards"
    elsewhere.mkdir()
    (elsewhere / ".beads").mkdir()
    (elsewhere / ".beads" / "beads.db").write_bytes(b"other board")
    beads_db.set_db("inner", str(elsewhere / "inner.db"))
    ref = beads_db.workspace_ref(ws["inner"])
    seen = []

    def runner(argv, cwd):
        seen.append((argv, cwd))
        # Only ``init`` writes a database -- measured on bd 1.3.4:
        # ``bd --db <elsewhere> config set ...`` leaves the ``.beads/beads.db``
        # beside its cwd untouched. ``create_board`` follows the init with
        # ``bd config set`` calls (the status/type declaration), so a stub
        # that writes on every call turns those declarations into a second
        # board.
        if "init" in argv:
            (elsewhere / "embeddeddolt").mkdir(exist_ok=True)
        return 0, "", ""

    cli_beads.create_board(ref, runner)
    init = [a for a, _ in seen if "init" in a]
    assert len(init) == 1, seen
    assert init[0] == [
        "bd", "--db", str(elsewhere / "inner.db"),
        "init", "--prefix", "inner", "--shared-server",
    ]
    # The init ran in the board's own root, so a board already beside it was
    # not consulted and the new one landed at the path the board names.
    assert seen[0][1] == str(elsewhere)
    assert (elsewhere / "embeddeddolt").is_dir()
    assert (elsewhere / ".beads" / "beads.db").read_bytes() == b"other board"


def test_a_failed_init_raises_in_the_binaries_words(ws, tmp_path):
    elsewhere = tmp_path / "boards"
    elsewhere.mkdir()
    beads_db.set_db("inner", str(elsewhere / "inner.db"))
    ref = beads_db.workspace_ref(ws["inner"])
    with pytest.raises(cli_beads.BeadsError, match="creating the board inner"):
        cli_beads.create_board(ref, lambda argv, cwd: (1, "", "boom"))
    assert not (elsewhere / "embeddeddolt").exists()


def test_a_directory_nobody_vouched_for_still_gets_the_refusal(tmp_path):
    with pytest.raises(cli_beads.BeadsError, match="no board"):
        cli_beads.plan(
            ["list"], tmp_path / "typo", None,
            db_exists=False, jsonl_exists=False,
        )


def test_a_tracked_jsonl_is_still_rebuilt_rather_than_started_empty(ws, tmp_path):
    """A fresh clone has the JSONL and no database. Creating an empty board
    there instead of importing would lose every issue the checkout carries,
    so the rebuild keeps precedence over the create."""
    beads = Path(ws["outer"].path) / ".beads"
    beads.mkdir(parents=True)
    (beads / "issues.jsonl").write_text("", encoding="utf-8")
    cmds = cli_beads.plan(
        ["list"], Path(ws["outer"].path), None,
        db_exists=False, jsonl_exists=True,
    )
    # init, then the one import sequence (cli_beads.import_plan), then the
    # caller's own command. The steps are spelled out because each of them
    # is a thing bd refuses to do without. Every one names the board with
    # ``--db`` -- ``bd init`` writes its Dolt directory beside that path, so
    # leaving it off would put the board somewhere else entirely.
    assert cmds[0][1:3] == ["--db", str(beads / "beads.db")]
    assert cmds[0][3:] == ["init", "--prefix", "outer", "--shared-server"]
    assert [c[3] for c in cmds[1:]] == ["config", "config", "import", "dolt", "list"]
    # ``bd config set status.custom <value>`` -- the value is the 7th word,
    # after the ``--db`` the whole plan always carries.
    assert cmds[2][4:7] == ["set", "status.custom", cli_beads.BD_STATUS_CUSTOM]
    assert "--allow-stale" in cmds[3]
    assert cmds[3][-2] == "-i" and cmds[3][-1].endswith("issues.jsonl")


def test_only_a_vouched_board_may_be_created(ws, tmp_path, monkeypatch):
    monkeypatch.setattr(cli_beads, "repo_root", lambda cwd=None: None)
    plain = tmp_path / "plain"
    plain.mkdir()
    assert cli_beads.autocreatable(beads_db.plain_ref(plain)) is False
    assert cli_beads.autocreatable(beads_db.workspace_ref(ws["inner"])) is True
    beads_db.set_db(beads_db.INBOX_BOARD, str(tmp_path / "d.db"))
    assert cli_beads.autocreatable(beads_db.inbox_ref()) is False


def test_a_remote_board_is_never_created_on_this_machine(ws, tmp_path, monkeypatch):
    """A remote declaration is not a root this daemon may write under (review ①).

    ``listing()`` draws a remote-only declaration with ``root: ""`` and puts
    the board's NAME in ``workspace``. ``autocreatable`` used to answer
    ``bool(ref.workspace)``, so that row said YES; ``create_board`` then ran
    with ``Path("")`` — which is ``Path(".")`` — and built ``.beads/`` in
    whatever directory the caller stood in, before the board's own path (also
    ``""``) was handed on. Measured on the reviewed tip: 14 entries.

    The HTTP path was already safe (``Board.init_board`` refuses a remote
    name first); this is the command line's half.
    """
    monkeypatch.setattr(cli_beads, "repo_root", lambda cwd=None: None)
    beads_db.set_remote("stray", "wsl-host")
    rows = {r["board"]: r for r in beads_db.listing(None)}
    assert rows["stray"]["transport"] == "remote"
    ref = beads_db.BoardRef(
        name="stray", db=rows["stray"]["db"], root=rows["stray"]["root"],
        workspace=rows["stray"]["workspace"],
    )
    assert ref.root == "" and ref.db == ""
    assert cli_beads.autocreatable(ref) is False
    refusal = cli_beads.remote_board_error(ref)
    assert refusal and "wsl-host" in refusal


def test_setting_up_a_remote_board_is_refused_before_anything_is_written(
    ws, tmp_path, monkeypatch,
):
    """The whole command, not only the predicate.

    A matching predicate with ``init_workspace`` still calling ``init_board``
    would keep the damage. This drives the real entry point with the caller
    standing in a fresh directory and checks that directory afterwards.
    """
    monkeypatch.setattr(cli_beads, "repo_root", lambda cwd=None: None)
    beads_db.set_remote("stray", "wsl-host")
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.chdir(caller)

    def never(*a, **k):  # pragma: no cover -- reaching this is the failure
        raise AssertionError("the runner was asked to build a remote board")

    monkeypatch.setattr(cli_beads, "_subprocess_runner", never)
    with pytest.raises(cli_beads.BeadsError) as caught:
        # --shared-server is passed so the refusal under test is the REMOTE
        # one: without it init_workspace refuses earlier, on the missing
        # flag, and this test would be measuring that instead.
        cli_beads.init_workspace(
            ["init", "--workspace", "stray", "--shared-server"], str(caller))
    assert "wsl-host" in str(caught.value)
    assert not (caller / ".beads").exists(), "the caller's directory was polluted"


def test_a_remote_board_is_refused_as_remote_on_a_machine_without_bd(
    ws, tmp_path, monkeypatch,
):
    """The remote refusal comes BEFORE ``_require_br()`` (claunch-0p37f).

    A remote board cannot be set up here whether or not ``bd`` is installed,
    so the actionable answer is the remote one. The daemon's half of this
    guard (``Board.init_board``) already checks the remote host first; the
    command line checked ``bd`` first, and on a machine without it (the
    Windows pool) answered "'bd' is not installed" instead. ``which`` is
    stubbed where ``fake_br`` stubs it, so this bites on every machine.
    """
    monkeypatch.setattr(cli_beads, "repo_root", lambda cwd=None: None)
    monkeypatch.setattr(cli_beads.shutil, "which", lambda name: None)
    beads_db.set_remote("stray", "wsl-host")
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.chdir(caller)

    def never(*a, **k):  # pragma: no cover -- reaching this is the failure
        raise AssertionError("the runner was asked to build a remote board")

    monkeypatch.setattr(cli_beads, "_subprocess_runner", never)
    with pytest.raises(cli_beads.BeadsError) as caught:
        cli_beads.init_workspace(
            ["init", "--workspace", "stray", "--shared-server"], str(caller))
    message = str(caught.value)
    assert "wsl-host" in message
    assert "not installed" not in message
    assert not (caller / ".beads").exists(), "the caller's directory was polluted"


# --------------------------------------------------------------------------- #
# setting a board up in full: claunch beads init --workspace / the Settings button
# --------------------------------------------------------------------------- #
def _importing_stub(rows):
    """The rows ``bd import`` of ``rows`` leaves, as ``bd export`` shows them.

    Models the two measured behaviours the rebuild compare reads (2026-11-21,
    isolated embedded boards), because a stub that answered "everything
    survived" would make the compare pass vacuously:

    * a row whose status is ``tombstone`` is skipped;
    * an edge with a tombstone at either end is skipped with
      ``Skipped dependency: ... target not found``.
    """
    tombstoned = {r.get("id") for r in rows
                  if (r.get("status") or "").lower() == "tombstone"}
    kept = []
    for row in rows:
        if row.get("id") in tombstoned:
            continue
        copy = dict(row)
        if copy.get("dependencies"):
            copy["dependencies"] = [
                d for d in copy["dependencies"]
                if d.get("issue_id") not in tombstoned
                and d.get("depends_on_id") not in tombstoned
            ]
        kept.append(copy)
    return kept


def _making_runner(seen=None, imported=None, drop=()):
    """A runner standing in for ``bd``: ``init`` writes the database the
    ``--db`` names, ``import`` records what the file it was given holds, and
    ``export --all`` answers that.

    ``bd init`` writes ``embeddeddolt`` beside ``--db`` (measured on 1.3.4),
    so this writes there rather than to ``<cwd>/.beads/`` -- otherwise the
    stub would put the board somewhere the real binary never would, and a
    test that passes on the stub would say nothing about bd.

    **The import answers from the file it was handed**, not from a list a
    test passed separately: that is what bd does, and it means a test cannot
    accidentally describe a different file than the one the rebuild read. A
    rebuild now compares the board against its JSONL, so a stub answering
    "nothing" would fail a rebuild that went exactly right, and one answering
    "everything present" would pass a rebuild that lost rows.

    ``drop`` names row ids to leave out of the export anyway -- a rebuild
    that loses rows despite an honest import, which is what the compare's
    failing branch needs.
    """
    boards: dict = imported if imported is not None else {}

    def runner(argv, cwd):
        if seen is not None:
            seen.append((list(argv), cwd))
        if "init" in argv:
            db = Path(argv[argv.index("--db") + 1])
            (db.parent / beads_db.DOLT_DIR_NAME).mkdir(parents=True, exist_ok=True)
            return 0, "", ""
        if "export" in argv:
            db = Path(argv[argv.index("--db") + 1])
            kept = boards.get(str(db))
            if kept is None:
                return 0, "", ""
            kept = [r for r in kept if r.get("id") not in drop]
            return 0, "".join(json.dumps(r) + "\n" for r in kept), ""
        if "import" in argv:
            db = Path(argv[argv.index("--db") + 1])
            path = Path(argv[argv.index("-i") + 1]) if "-i" in argv else None
            rows = cli_beads._read_jsonl_rows(path) if path else []
            boards[str(db)] = _importing_stub(rows)
            return 0, "", ""
        return 0, "", ""

    return runner


def test_setting_a_board_up_makes_the_database_the_policy_and_the_gitignore(ws):
    """What a board needs beside it comes with it: without the declaration a
    status filter on in_ready/in_review is refused, without the .gitignore
    lines the engine's files show up for 'git add .'."""
    ref = beads_db.workspace_ref(ws["inner"])
    beads = Path(ref.root) / ".beads"
    seen = []
    result = cli_beads.init_board(ref, _making_runner(seen))
    argvs = [argv for argv, _cwd in seen]
    assert argvs[0] == [
        "bd", "--db", str(beads / "beads.db"), "init", "--prefix", "inner",
        "--shared-server"]
    # Then the declaration bd actually reads (the policy.yaml below is not).
    # Exactly once each: import is not involved here, so create_board is the
    # only declarer.
    assert [a[4:6] for a in argvs[1:]] == [["set", "types.custom"],
                                           ["set", "status.custom"]]
    assert result["created"] is True and result["imported"] is False
    assert result["prefix"] == "inner"
    assert result["policy"] is True and result["gitignore"] is True
    assert result["state"] == {
        "database": True, "policy": cli_beads.POLICY_DECLARED,
        "gitignore": True, "complete": True,
    }
    assert cli_beads.policy_state(beads) == cli_beads.POLICY_DECLARED
    assert ".br-wal-index-*/" in (beads / ".gitignore").read_text(encoding="utf-8")


def test_the_jsonl_rebuild_path_declares_the_statuses_exactly_once(ws):
    """The declaration is written once, from ONE of the two functions that
    compose it.

    ``create_board`` sets both keys and ``import_plan`` opens with the same
    two ``config set`` calls, so a rebuild that ran both declared them twice
    -- measured argv order before this was fixed: init, config, config,
    config, config, import, dolt commit. Nothing caught it: the ``plan()``
    test counts the words in ONE composed list, which was correct all along,
    while ``init_board`` passed that list alongside a second declaration.

    ``create_board(declare=False)`` is the fix, and this is what bites if it
    is reverted.
    """
    ref = beads_db.workspace_ref(ws["outer"])
    beads = Path(ref.root) / ".beads"
    beads.mkdir(parents=True)
    (beads / "issues.jsonl").write_text("", encoding="utf-8")
    seen = []
    result = cli_beads.init_board(ref, _making_runner(seen))
    argvs = [argv for argv, _cwd in seen]
    declares = [a for a in argvs if a[3] == "config" and a[4] == "set"]
    assert len(declares) == 2, [a[3:] for a in argvs]
    assert [a[5] for a in declares] == ["types.custom", "status.custom"]
    # And they all precede the import: bd validates each row against them.
    assert argvs.index(declares[1]) < next(
        i for i, a in enumerate(argvs) if a[3] == "import")
    assert result["created"] is True and result["imported"] is True


def test_a_first_board_that_needs_no_import_is_still_declared_exactly_once(ws):
    """The other ``init_board`` branch: no JSONL, so ``create_board`` is the
    only declarer and it must NOT be given ``declare=False``.

    Its default is ``True`` today, so this passes by luck. It is here because
    the natural-looking cleanup -- "``create_board`` never declares, let the
    caller do it" -- would silently leave this board undeclared, and then
    every ``--status in_ready`` on it is refused. That refactor is the one to
    bite, not a mutation.
    """
    ref = beads_db.workspace_ref(ws["inner"])
    seen = []
    result = cli_beads.init_board(ref, _making_runner(seen))
    argvs = [argv for argv, _cwd in seen]
    declares = [a for a in argvs if a[3] == "config" and a[4] == "set"]
    assert len(declares) == 2, [a[3:] for a in argvs]
    assert [a[5] for a in declares] == ["types.custom", "status.custom"]
    assert result["created"] is True and result["imported"] is False


def test_setting_up_a_board_that_is_there_finishes_it_and_leaves_the_database(ws):
    """A board that is already there has its declaration asked for and gets
    the files it lacks; ``init`` never runs, which bd would refuse anyway.

    The runner is narrow on purpose: ``init`` raises, everything else
    answers. A stub that raised on EVERY call would silently become a test
    of "no board command runs at all", and ``init_board`` does ask
    (``bd config get`` per key) before deciding what to set.

    It also REMEMBERS what it was told to set, because that is the property
    the second half of the test is about: bd answers ``config get`` with the
    value once it is set, so a stub frozen at "(not set)" would re-declare on
    every call and make "doing it again changes nothing" untestable. Measured
    on 1.3.4: ``get`` exits 0 both before and after, so the value text is
    what a real declaration_commands reads."""
    ref = beads_db.workspace_ref(ws["outer"])
    beads = Path(ref.root) / ".beads"
    beads.mkdir(parents=True)
    (beads / "beads.db").write_bytes(b"mine")
    (beads / ".gitignore").write_text("*.db\n", encoding="utf-8")
    seen = []
    stored = {}

    def runner(argv, cwd):
        seen.append((list(argv), cwd))
        assert "init" not in argv, f"init ran on a board that exists: {argv}"
        if argv[3:5] == ["config", "get"]:
            key = argv[5]
            # "not set" with exit 0 is how bd answers a missing key, which is
            # why declaration_commands reads the text and not the code.
            return 0, stored.get(key, f"{key} (not set)"), ""
        if argv[3:5] == ["config", "set"]:
            stored[argv[5]] = argv[6]
        return 0, "", ""

    assert cli_beads.setup_state(ref)["complete"] is False
    result = cli_beads.init_board(ref, runner)
    assert result["created"] is False and result["prefix"] is None
    assert result["policy"] is True and result["gitignore"] is True
    gets = [a for a, _ in seen if a[3:5] == ["config", "get"]]
    sets = [a for a, _ in seen if a[3:5] == ["config", "set"]]
    assert len(gets) == 2 and len(sets) == 2, seen
    assert (beads / "beads.db").read_bytes() == b"mine"
    assert (beads / ".gitignore").read_text(encoding="utf-8").startswith("*.db\n")
    # Once set up, doing it again changes nothing -- it asks, and writes
    # nothing because the answer says the keys are already there.
    seen.clear()
    again = cli_beads.init_board(ref, runner)
    assert (again["created"], again["policy"], again["gitignore"]) == (False, False, False)
    assert again["state"]["complete"] is True
    assert [a for a, _ in seen if a[3:5] == ["config", "set"]] == [], seen


def test_a_clone_with_a_tracked_jsonl_is_rebuilt_under_its_own_prefix(ws):
    """A fresh clone carries issues.jsonl and no database. Its board is filled
    from the JSONL, and new ids continue the prefix the old ones carry rather
    than switching to the board's name -- the rebuild plan() runs."""
    ref = beads_db.workspace_ref(ws["outer"])
    beads = Path(ref.root) / ".beads"
    beads.mkdir(parents=True)
    (beads / "issues.jsonl").write_text('{"id":"legacy-1"}\n', encoding="utf-8")
    (beads / "config.yaml").write_text("issue_prefix: legacy\n", encoding="utf-8")
    seen = []
    result = cli_beads.init_board(ref, _making_runner(seen))
    argvs = [argv for argv, _cwd in seen]
    assert argvs[0] == [
        "bd", "--db", str(beads / "beads.db"), "init", "--prefix", "legacy",
        "--shared-server"]
    # The import half is cli_beads.import_plan -- the same function plan()
    # uses, so a rebuild from either door runs the same four steps. The
    # declaration is NOT run twice: create_board takes declare=False on this
    # path because import_plan opens with the same two ``config set`` calls.
    assert argvs[1:5] == cli_beads.import_plan(ref)
    assert [a[3] for a in argvs[1:5]] == ["config", "config", "import", "dolt"]
    assert "--allow-stale" in argvs[3]
    assert result["created"] is True and result["imported"] is True
    assert result["prefix"] == "legacy"


def test_a_failed_import_is_reported_in_the_binaries_words(ws):
    ref = beads_db.workspace_ref(ws["outer"])
    beads = Path(ref.root) / ".beads"
    beads.mkdir(parents=True)
    (beads / "issues.jsonl").write_text("{}\n", encoding="utf-8")
    making = _making_runner()

    def runner(argv, cwd):
        return (1, "", "bad line 1") if "import" in argv else making(argv, cwd)

    with pytest.raises(cli_beads.BeadsError, match="bad line 1"):
        cli_beads.init_board(ref, runner)


def test_a_rebuild_that_loses_a_row_fails_loudly(ws):
    """The compare's failing branch, which is the whole reason it exists.

    Row count alone let 8 tombstones vanish unremarked once (claunch-a75yp).
    A rebuild that silently comes up short is the same failure with a
    different cause, so it has to be an error rather than a quiet answer.
    """
    ref = beads_db.workspace_ref(ws["outer"])
    beads = Path(ref.root) / ".beads"
    beads.mkdir(parents=True)
    (beads / "issues.jsonl").write_text(
        '{"id":"keep-me"}\n{"id":"lose-me"}\n', encoding="utf-8")
    with pytest.raises(cli_beads.BeadsError, match="does not match"):
        cli_beads.init_board(ref, _making_runner(drop={"lose-me"}))


def test_the_rebuild_reports_the_tombstones_and_edges_it_drops(ws):
    """Tombstones are dropped on purpose (user decision th-820326
    m-e7f2f85a). The rebuild must SAY so -- a silent drop is what let 8 of
    them vanish before -- and must not fail for it.

    The edge that touched the tombstone goes with it, measured: bd answers
    ``Skipped dependency: ... target not found``, so counting it as a loss
    would fail every board that ever had one.
    """
    ref = beads_db.workspace_ref(ws["outer"])
    beads = Path(ref.root) / ".beads"
    beads.mkdir(parents=True)
    rows = [
        {"id": "live-1", "status": "open",
         "dependencies": [{"issue_id": "live-1", "depends_on_id": "live-2",
                           "type": "blocks"},
                          {"issue_id": "live-1", "depends_on_id": "gone",
                           "type": "blocks"}]},
        {"id": "live-2", "status": "open"},
        # A tombstone with an edge FROM it: the row is skipped, so the edge
        # has no source to hang on -- the other half of the predicate.
        {"id": "gone", "status": "tombstone",
         "dependencies": [{"issue_id": "gone", "depends_on_id": "live-2",
                           "type": "blocks"}]},
    ]
    (beads / "issues.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    result = cli_beads.init_board(ref, _making_runner())
    assert result["imported"] is True
    compare = result["compare"]
    assert compare["dropped"] == 1
    assert compare["dropped_edges"] == 2, compare
    assert compare["before"] == {"issues": 2, "comments": 0, "edges": 1}
    assert compare["after"] == compare["before"]


def test_the_rebuild_leaves_no_empty_beads_db_directory(ws):
    """``--db`` is a pin: ``bd init`` creates the path it was given even when
    the database lives elsewhere. It is removed right after the init, and
    ``rmdir`` is what makes that safe -- a populated directory refuses.

    The stub creates it on ``init`` the way bd does, so this fails if the
    cleanup is dropped rather than passing because the stub never made one.
    """
    ref = beads_db.workspace_ref(ws["outer"])
    beads = Path(ref.root) / ".beads"
    beads.mkdir(parents=True)
    (beads / "issues.jsonl").write_text('{"id":"one"}\n', encoding="utf-8")
    inner = _making_runner()

    def runner(argv, cwd):
        if "init" in argv:
            # Both shapes bd produces, so the test does not depend on which
            # one this path takes: the empty pin directory AND the real store.
            (beads / "beads.db").mkdir(exist_ok=True)
        return inner(argv, cwd)

    cli_beads.init_board(ref, runner)
    assert not (beads / "beads.db").exists(), "the empty pin directory survived"


def test_the_rebuild_never_removes_a_populated_beads_db(ws):
    """The guard that keeps the cleanup from being a data-loss bug.

    ``rmdir`` refuses a directory with anything inside, so a board that
    really lives at the ``--db`` path cannot be lost to the cleanup.
    """
    ref = beads_db.workspace_ref(ws["outer"])
    beads = Path(ref.root) / ".beads"
    beads.mkdir(parents=True)
    (beads / "issues.jsonl").write_text('{"id":"one"}\n', encoding="utf-8")
    inner = _making_runner()

    def runner(argv, cwd):
        if "init" in argv:
            (beads / "beads.db").mkdir(exist_ok=True)
            (beads / "beads.db" / "precious").write_text("rows")
        return inner(argv, cwd)

    cli_beads.init_board(ref, runner)
    assert (beads / "beads.db" / "precious").read_text() == "rows"


def test_a_policy_claunch_cannot_extend_is_reported_and_left_alone(ws):
    """A policy.yaml that is not a mapping is br's to refuse; setting the
    board up neither rewrites it nor calls the board unfinished for it."""
    ref = beads_db.workspace_ref(ws["outer"])
    beads = Path(ref.root) / ".beads"
    beads.mkdir(parents=True)
    (beads / "beads.db").write_bytes(b"")
    (beads / "policy.yaml").write_text("workflow: [a, b]\n", encoding="utf-8")
    assert cli_beads.policy_state(beads) == cli_beads.POLICY_UNREADABLE
    result = cli_beads.init_board(ref, _making_runner())
    assert result["policy"] is False
    assert (beads / "policy.yaml").read_text(encoding="utf-8") == "workflow: [a, b]\n"
    assert result["state"]["complete"] is True


@pytest.mark.parametrize("text, state", [
    (None, cli_beads.POLICY_MISSING),
    ("", cli_beads.POLICY_MISSING),
    ("other: 1\n", cli_beads.POLICY_MISSING),
    ("workflow:\n  statuses: [in_ready]\n", cli_beads.POLICY_MISSING),
    ("workflow:\n  statuses: [in_ready, in_review, x]\n", cli_beads.POLICY_DECLARED),
    ("workflow:\n  statuses: in_review\n", cli_beads.POLICY_UNREADABLE),
    ("[1, 2]\n", cli_beads.POLICY_UNREADABLE),
    ("workflow: {statuses: [\n", cli_beads.POLICY_UNREADABLE),
])
def test_the_policy_state_the_card_shows(tmp_path, text, state):
    if text is not None:
        (tmp_path / "policy.yaml").write_text(text, encoding="utf-8")
    assert cli_beads.policy_state(tmp_path) == state


def test_a_board_is_named_as_the_settings_page_names_it(ws, monkeypatch):
    """By its workspace's name, by that workspace's directory, and not at all
    for a name no board has."""
    assert cli_beads.board_named("inner").root == ws["inner"].path
    monkeypatch.setattr(
        workspaces, "find",
        lambda token, doc=None: ws["outer"] if token == ws["outer"].path else None,
    )
    assert cli_beads.board_named(ws["outer"].path).name == "outer"
    assert cli_beads.board_named("ghost") is None


@pytest.mark.parametrize("args, wanted", [
    (["init", "--workspace", "inner"], True),
    (["init", "--workspace=inner"], True),
    (["init", "--prefix", "x"], False),
    (["init"], False),
    (["list", "--workspace", "inner"], False),
    ([], False),
])
def test_only_init_with_a_workspace_is_claunch_s_own(args, wanted):
    assert cli_beads.wants_workspace_init(args) is wanted


@pytest.fixture
def fake_br(monkeypatch):
    """``br`` installed, and every command it would run answered in-process."""
    seen = []
    monkeypatch.setattr(cli_beads.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(cli_beads, "_subprocess_runner", _making_runner(seen))
    return seen


def test_claunch_beads_init_with_a_workspace_sets_that_board_up(ws, fake_br, capsys):
    assert cli_beads.run(
        ["init", "--workspace", "inner", "--shared-server"]) == 0
    out = capsys.readouterr().out
    assert "board inner:" in out
    assert "created (prefix inner)" in out
    assert "declares in_ready, in_review (written)" in out
    assert "br 0.7 lines added" in out
    assert [argv for argv, _cwd in fake_br][0] == [
        "bd", "--db", str(Path(ws["inner"].path) / ".beads" / "beads.db"),
        "init", "--prefix", "inner", "--shared-server"]
    # The declaration bd actually reads, in the same run -- see
    # cli_beads.declaration_commands. It comes from create_board here, so a
    # new board is declared exactly once.
    sets = [a for a, _ in fake_br if a[3] == "config" and "set" in a]
    assert len(sets) == 2, sets
    # A second run finds everything there and says so. It asks (two
    # ``config get``) but the fake answers "not set", so it writes again --
    # what must not happen is a second ``init``.
    assert cli_beads.run(["init", "--workspace=inner", "--shared-server"]) == 0
    out = capsys.readouterr().out
    assert "already there" in out
    assert len([a for a, _ in fake_br if "init" in a]) == 1


def test_claunch_beads_init_with_a_workspace_answers_json(ws, fake_br, capsys):
    import json

    assert cli_beads.run(
        ["init", "--workspace", "outer", "--json", "--shared-server"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["board"]["board"] == "outer"
    assert doc["created"] is True and doc["state"]["complete"] is True


def test_claunch_beads_init_names_the_boards_there_are(ws, fake_br):
    with pytest.raises(cli_beads.BeadsError, match="no board named 'ghost'.*inner"):
        cli_beads.run(["init", "--workspace", "ghost", "--shared-server"])
    assert fake_br == []


def test_claunch_beads_init_with_a_workspace_takes_no_prefix(ws, fake_br):
    """The prefix is the board's name, as on the Settings page; br's own
    init, without --workspace, is where a prefix is chosen."""
    with pytest.raises(cli_beads.BeadsError, match="no other options.*--prefix"):
        cli_beads.run(
            ["init", "--workspace", "inner", "--prefix", "x", "--shared-server"])
    assert fake_br == []


# --------------------------------------------------------------------------- #
# --shared-server is required (claunch-w7s0y)
# --------------------------------------------------------------------------- #
def test_init_with_a_workspace_but_no_shared_server_is_refused_before_bd_runs(
        ws, fake_br):
    """The flag is REQUIRED, and the refusal comes before anything is spawned.

    A board created embedded is the wrong storage mode from its first row on
    this machine (every board here reads through one shared Dolt server), so
    the cost of a wrong default is a migration. The assertion on ``fake_br``
    is the load-bearing half: a version that raised *after* calling ``bd
    init`` would leave exactly the embedded board this refuses to make, and
    an exit code alone would not show it.
    """
    with pytest.raises(cli_beads.BeadsError) as caught:
        cli_beads.run(["init", "--workspace", "inner"])
    message = str(caught.value)
    # The exact command to re-run, name and all -- an operator is meant to
    # copy this line, not to work out which flag was meant.
    assert "claunch beads init --workspace inner --shared-server" in message
    assert fake_br == [], "bd ran for a board that was refused"


def test_the_flag_is_checked_before_the_run_time_prerequisites(ws, monkeypatch):
    """The refusal comes BEFORE ``_require_br()``, and that order is a contract.

    Another session (claunch-9jgr2) renders the command this message names,
    ``shlex.split``s it and feeds it to ``init_workspace`` with ``_require_br``
    swapped for a sentinel -- reaching the sentinel is its green. So the
    required-flag check has to happen first for a flagless call: if the order
    were swapped, a machine with no ``bd`` installed would report "bd is not
    installed" for a command whose actual problem is the missing flag, and
    that downstream test would pass on a code path it never reaches.

    ``_require_br`` raising is the probe: it must NOT be called. (A mutant
    that moves the refusal below ``_require_br`` survives every other test in
    this file, because ``fake_br`` installs a ``bd`` that exists.)
    """
    def boom():
        raise AssertionError("_require_br ran before the missing --shared-server "
                             "was reported")

    monkeypatch.setattr(cli_beads, "_require_br", boom)
    with pytest.raises(cli_beads.BeadsError) as caught:
        cli_beads.run(["init", "--workspace", "inner"])
    assert "--shared-server" in str(caught.value)


def test_init_plan_writes_the_flag_where_the_board_is_created(ws):
    """The pure half: the value reaches the argv ``bd`` is forked with.

    ``init_workspace`` could accept the flag and drop it on the way down --
    ``init_board`` -> ``create_board`` -> ``init_plan`` is three hops, and
    only the last one touches the argv. Nothing else in the stack asserts
    that the flag survived them.
    """
    ref = beads_db.workspace_ref(ws["inner"])
    assert cli_beads.init_plan(
        ref, shared_server=True).argv == [
            "bd", "--db", ref.db, "init", "--prefix", "inner",
            "--shared-server"]
    # And the default is the same argv: no board is created embedded
    # (claunch-f9sd1).
    assert cli_beads.init_plan(ref).argv == cli_beads.init_plan(
        ref, shared_server=True).argv


def test_the_jsonl_rebuild_path_carries_the_flag_too(ws):
    """The OTHER branch of ``init_board`` -- a rebuild from a tracked
    ``issues.jsonl`` -- composes its argv through ``create_board`` as well.

    Both call sites were threaded separately; a fix that reached only the
    plain path would leave every clone rebuilt embedded while the direct
    ``init --workspace`` looked right.
    """
    ref = beads_db.workspace_ref(ws["outer"])
    beads = Path(ref.root) / ".beads"
    beads.mkdir(parents=True)
    (beads / "issues.jsonl").write_text("", encoding="utf-8")
    seen = []
    cli_beads.init_board(ref, _making_runner(seen), shared_server=True)
    creates = [a for a, _cwd in seen if "init" in a]
    assert creates, seen
    assert all("--shared-server" in a for a in creates), creates


def test_the_flag_does_not_change_the_other_init_options(ws, fake_br, capsys):
    """``--json`` and the ``--workspace=NAME`` spelling still work with it.

    The flag was inserted into the same ``parse_known_args`` that REFUSES
    leftovers, so the risk is that it was admitted by widening the refusal
    rather than by declaring it -- in which case a typo would also pass.
    """
    assert cli_beads.run(["init", "--workspace=inner", "--shared-server"]) == 0
    capsys.readouterr()
    assert cli_beads.run(
        ["init", "--workspace=inner", "--json", "--shared-server"]) == 0
    import json

    doc = json.loads(capsys.readouterr().out)
    assert doc["board"]["board"] == "inner"
    # A misspelling is still refused, and refused by name. (A prefix of a
    # real option -- ``--shared-serve`` -- is argparse's own abbreviation
    # and is accepted; this spells something no option starts with.)
    with pytest.raises(cli_beads.BeadsError, match="no other options.*--sharedserver"):
        cli_beads.run(["init", "--workspace", "inner", "--sharedserver"])


# --------------------------------------------------------------------------- #
# the setting is machine-local
# --------------------------------------------------------------------------- #
def test_the_section_is_not_synced_between_machines():
    """The values are absolute paths, which mean nothing on another machine —
    the same reason ``workspaces`` is absent from the default sections."""
    from claude_launcher import sync

    assert beads_db.SECTION not in sync.DEFAULT_SECTIONS


def test_the_registry_lives_under_one_section(ws, tmp_path):
    beads_db.set_db("outer", str(tmp_path / "o.db"))
    doc = store.load()
    assert doc[beads_db.SECTION][beads_db.BOARDS_KEY]["outer"] == str(tmp_path / "o.db")


def test_the_command_line_runner_reads_utf8_output_whole():
    """br writes UTF-8. Read with the locale codec (cp949 on this machine),
    the first Korean byte kills subprocess.run's reader thread and
    create_board would judge a partial stdout
    (claunch-gds6-subprocess-decode-cp949-ja5ih)."""
    import sys

    code = "import sys; sys.stdout.buffer.write('보드를 만들었다'.encode('utf-8'))"
    rc, out, _err = cli_beads._subprocess_runner(
        [sys.executable, "-c", code], cwd=os.getcwd()
    )

    assert rc == 0
    assert out == "보드를 만들었다"


# --------------------------------------------------------------------------- #
# a board migrated to a Dolt server is a board (claunch-d4z32)
# --------------------------------------------------------------------------- #
def _server_mode_board(beads, *, port_file=True):
    """The shape a migrated board has, measured on bd 1.3.4 (2026-11-20).

    ``beads.db`` is a DIRECTORY, there is no ``embeddeddolt``, and
    ``dolt-server.port`` records the port. Nothing about it looks like either
    of the two layouts this module used to know.
    """
    beads.mkdir(parents=True, exist_ok=True)
    (beads / "beads.db").mkdir()
    if port_file:
        (beads / "dolt-server.port").write_text("3308\n", encoding="utf-8")
        mode = "server"
    else:
        # A hull is a REFUSED init: metadata never got its mode written, or
        # still says embedded. Writing "server" here would make the canon
        # (rightly) call it a board and this fixture would be testing the
        # wrong thing -- it was, when the canon branch landed.
        mode = "embedded"
    (beads / "metadata.json").write_text(
        '{"dolt_mode": "%s", "dolt_server_port": 3308}' % mode,
        encoding="utf-8")
    return beads


def test_a_migrated_server_board_is_present(ws):
    """**Measured failure, not a hypothetical.**

    After a board is migrated to a Dolt server, ``beads.db`` is a directory
    and ``embeddeddolt`` does not exist, so the two layouts this predicate
    knew both answered False. ``False`` is the branch that CREATES a board,
    so ``claunch beads list`` refused a board ``bd`` reads fine with "start
    one at the repository root".
    """
    root = Path(ws["outer"].path)
    beads = _server_mode_board(root / ".beads")
    assert (beads / "beads.db").is_dir()
    assert not (beads / "embeddeddolt").exists()
    assert beads_db.workspace_ref(ws["outer"]).exists() is True


def test_a_migrated_server_board_is_not_created_again(ws):
    """The consequence the parent's brief named: the first ``claunch beads``
    against a migrated workspace must not mint a new board over it."""
    root = Path(ws["outer"].path)
    _server_mode_board(root / ".beads")
    ref = beads_db.workspace_ref(ws["outer"])
    seen = []
    cli_beads.create_board(
        ref, lambda argv, cwd: (seen.append(argv), (0, "", ""))[1])
    assert seen == [], f"a board was created over a migrated one: {seen}"


def test_the_empty_husk_a_refused_init_leaves_is_not_a_board(ws):
    """The other side of the same test: ``beads.db`` as an EMPTY directory,
    with no port file, is what a failed ``bd init`` leaves -- and it must
    keep reading as absent, or the retry that would fix it is refused as
    "board already there"."""
    root = Path(ws["outer"].path)
    beads = _server_mode_board(root / ".beads", port_file=False)
    assert (beads / "beads.db").is_dir()
    assert beads_db.workspace_ref(ws["outer"]).exists() is False


def test_the_cli_finds_a_migrated_board_and_reads_it(ws, monkeypatch, capsys):
    """Through ``cli_beads.run`` -- the path a session actually takes.

    This is the assertion the brief asked for: "claunch finds the board and
    does not create it". It failed before the fix with ``no board at ... --
    start one at the repository root``.
    """
    root = Path(ws["outer"].path)
    _server_mode_board(root / ".beads")
    ran = []

    class _Done:
        returncode = 0
        stdout = "[]"
        stderr = ""

    def fake_run(argv, **kwargs):
        ran.append(list(argv))
        return _Done()

    # ``run()`` forks ``subprocess.run`` DIRECTLY (it needs the caller's
    # stdio), not through ``_subprocess_runner`` -- so the seam to replace is
    # this one. Measured: patching the other let the real bd run and try to
    # dial 3308.
    monkeypatch.setattr(cli_beads.subprocess, "run", fake_run)
    monkeypatch.setattr(cli_beads.shutil, "which", lambda name: "/usr/bin/bd")
    assert cli_beads.run(["list", "--json"], cwd=str(root)) == 0
    assert ran, "the board was never read"
    assert not any("init" in a for a in ran), f"a board was created: {ran}"


def _shared_server_board(beads):
    """The shape the migration actually TARGETS -- and the one the first fix
    to ``exists()`` still missed.

    Measured on this machine (bd 1.3.4, 2026-11-20), a shared-server board's
    ``.beads/`` holds ``README.md``, ``config.yaml``, ``hooks/`` and
    ``metadata.json`` and nothing else: there is no ``beads.db`` (file OR
    directory), no ``dolt-server.port`` and no ``embeddeddolt``, because the
    database lives on the machine's shared server.

    The earlier fix keyed on ``beads.db`` being a directory with a port
    file, which is the ``--server --server-port N`` shape -- the one claunch
    FORBIDS on its own creation paths. So the tests passed while the real
    target read as absent.
    """
    beads.mkdir(parents=True, exist_ok=True)
    (beads / "metadata.json").write_text(
        '{"dolt_mode": "server", "dolt_database": "gds6"}', encoding="utf-8")
    (beads / "config.yaml").write_text(
        "dolt:\n    shared-server: true\n", encoding="utf-8")
    (beads / "hooks").mkdir()
    return beads


def test_a_shared_server_board_is_present_with_no_local_layout(ws):
    """The migration's actual destination: no ``beads.db``, no ``embeddeddolt``."""
    root = Path(ws["outer"].path)
    beads = _shared_server_board(root / ".beads")
    assert not (beads / "beads.db").exists()
    assert not (beads / "embeddeddolt").exists()
    assert not (beads / "dolt-server.port").exists()
    assert beads_db.workspace_ref(ws["outer"]).exists() is True


def test_the_cli_does_not_call_a_shared_server_board_absent(ws, monkeypatch):
    """``cli_beads.run`` must not take the "no board -- create one" branch.

    A connection failure is FINE here -- the server is not running in this
    test. What must not happen is the refusal that tells the operator to
    create a board over one that already exists on a server.
    """
    root = Path(ws["outer"].path)
    _shared_server_board(root / ".beads")
    ran = []

    class _Done:
        returncode = 1
        stdout = ""
        stderr = "Error: failed to open database: Dolt server unreachable"

    def fake_run(argv, **kwargs):
        ran.append(list(argv))
        return _Done()

    monkeypatch.setattr(cli_beads.subprocess, "run", fake_run)
    monkeypatch.setattr(cli_beads.shutil, "which", lambda name: "/usr/bin/bd")
    # It may return non-zero (the server is down); it must not RAISE the
    # no-board error, which is the branch that creates a board.
    try:
        cli_beads.run(["list", "--json"], cwd=str(root))
    except cli_beads.BeadsError as exc:
        assert "no board at" not in str(exc), exc
    assert not any("init" in a for a in ran), f"a board was created: {ran}"


# --------------------------------------------------------------------------- #
# run()'s rebuild door -- plan()'s bootstrap chain, the other way in
# --------------------------------------------------------------------------- #
def _run_rebuild(ws, monkeypatch, rows, drop=()):
    """Drive ``cli_beads.run`` down the rebuild branch and answer the code.

    ``run()`` forks ``subprocess.run`` directly for the chain and reaches
    ``_subprocess_runner`` for the compare, so both seams are replaced with
    the same honest stub -- one that answers ``export`` with what an import
    of the file it was handed would leave.
    """
    root = Path(ws["outer"].path)
    beads = root / ".beads"
    beads.mkdir(parents=True, exist_ok=True)
    (beads / "issues.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    seen = []
    stub = _making_runner(seen, drop=drop)

    class _Done:
        def __init__(self, code, out, err):
            self.returncode, self.stdout, self.stderr = code, out, err

    def fake_run(argv, **kwargs):
        code, out, err = stub(argv, kwargs.get("cwd") or str(root))
        return _Done(code, out, err)

    monkeypatch.setattr(cli_beads.subprocess, "run", fake_run)
    monkeypatch.setattr(cli_beads, "_subprocess_runner", stub)
    monkeypatch.setattr(cli_beads.shutil, "which",
                        lambda name: "/usr/bin/" + name)
    return cli_beads.run(["list", "--json"], cwd=str(root)), seen, beads


def test_run_rebuild_door_removes_the_empty_pin_directory(ws, monkeypatch):
    """The second door into the rebuild must get the cleanup too.

    ``run()`` reaches a rebuild through ``plan()``'s bootstrap chain, not
    through ``init_board``, so a fix applied only there would leave every
    session's first command on a fresh clone with the empty directory.
    """
    root = Path(ws["outer"].path)
    beads = root / ".beads"
    beads.mkdir(parents=True)
    # The tracked export is what makes this a REBUILD rather than a plain
    # create: without it ``run()`` reaches ``create_board`` directly, which
    # has no ``plan()`` chain and no compare, and the test would pass or fail
    # for reasons unrelated to this code.
    (beads / "issues.jsonl").write_text(
        '{"id":"one","status":"open"}\n', encoding="utf-8")
    seen = []
    inner = _making_runner(seen)

    def stub(argv, cwd):
        # bd creates the pin path even though the data goes elsewhere --
        # modelled in the STUB, which is the seam ``create_board`` and the
        # compare both go through, not just the chain's ``subprocess.run``.
        # Putting it only on the latter left this test green under a mutation
        # that deleted the cleanup: the directory was never created at all.
        if "init" in argv:
            (beads / "beads.db").mkdir(exist_ok=True)
        return inner(argv, cwd)

    class _Done:
        def __init__(self, code, out, err):
            self.returncode, self.stdout, self.stderr = code, out, err

    def fake_run(argv, **kwargs):
        code, out, err = stub(argv, kwargs.get("cwd") or str(root))
        return _Done(code, out, err)

    monkeypatch.setattr(cli_beads.subprocess, "run", fake_run)
    monkeypatch.setattr(cli_beads, "_subprocess_runner", stub)
    monkeypatch.setattr(cli_beads.shutil, "which",
                        lambda name: "/usr/bin/" + name)
    code = cli_beads.run(["list", "--json"], cwd=str(root))
    assert code == 0, seen
    assert any("init" in a for a, _ in seen), "the rebuild never ran"
    assert not (beads / "beads.db").exists(), \
        "the empty pin directory survived run()'s rebuild"


def test_run_rebuild_door_fails_when_the_board_came_up_short(ws, monkeypatch):
    """The compare's failing branch on the ``run()`` door: non-zero, so a
    script sees it. A compare that only printed would leave every caller
    believing the rebuild worked."""
    rows = [{"id": "keep-me"}, {"id": "lose-me"}]
    code, seen, beads = _run_rebuild(ws, monkeypatch, rows, drop={"lose-me"})
    assert code != 0, "a rebuild that lost a row answered success"
    assert any("import" in a for a, _ in seen), seen


def test_the_daemon_retires_the_pin_before_it_serves_any_board():
    """Order matters at boot: the serve bootstrap must not see the retired
    keys, or it would read a stored address for a name it no longer lists.
    Pinned on the source because the step lives in ``daemon/__main__``'s
    boot, which no test starts end to end; ``build_app`` (which every test
    calls) must not run it at all."""
    import inspect

    from claude_launcher.daemon import __main__ as daemon_main
    from claude_launcher.daemon import api as api_mod

    text = inspect.getsource(daemon_main)
    retire = text.index("beads_db.retire_default_pin")
    boot = text.index("bd_serve_mod.bootstrap")
    assert retire < boot
    assert "retire_default_pin()" not in inspect.getsource(api_mod.build_app)
    assert "retire_default_pin)" not in inspect.getsource(api_mod.build_app)
    assert "ensure_default(" not in inspect.getsource(api_mod)
