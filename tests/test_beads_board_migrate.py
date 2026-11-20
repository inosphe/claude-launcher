"""Moving an embedded board onto a Dolt server (claunch-d4z32).

The procedure is judged by what it loses, so the tests are mostly about the
four axes and the two files, not about the happy path:

* **four axes** -- rows, comments, edges, tombstones. ``bd export`` carries
  the first two and tombstones; edges are a SEPARATE read. ``bd import``
  silently skips tombstones (claunch-a75yp measured 8 lost on the
  ``claunch`` board), so a comparison on row count alone passes while they
  vanish.
* **two files** -- ``config.yaml``'s ``dolt.shared-server`` is what bd
  obeys and ``metadata.json``'s ``dolt_mode`` is what claunch reads. A
  switch that writes one leaves the other saying something else, and
  ``bd config set dolt.shared-server false`` is not a usable revert (it
  exits 0 having written nothing when the server is down -- measured).

``bd`` never runs here: every fork is injected or replaced by a temporary
script on PATH.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from claude_launcher import beads_board_migrate as mig, beads_service, beads_db


@pytest.fixture
def board(tmp_path):
    """An embedded board's ``.beads/``: both mode files, as bd writes them."""
    beads = tmp_path / "alpha" / ".beads"
    beads.mkdir(parents=True)
    (beads / "metadata.json").write_text(json.dumps({
        "database": "dolt", "backend": "dolt", "dolt_mode": "embedded",
        "dolt_database": "alpha",
    }))
    (beads / "config.yaml").write_text("# beads config\nissue-prefix: ''\n")
    return beads


def _ref(beads):
    root = Path(beads).parent
    return beads_db.BoardRef(name=root.name, db=str(beads / "beads.db"),
                             root=str(root), workspace=str(root))


def _rows(*, issues=3, comments_per=2, tombstones=1):
    rows = []
    for i in range(issues):
        rows.append({
            "id": f"alpha-{i}", "title": f"issue {i}", "status": "open",
            "comments": [{"id": f"c{i}-{j}", "text": "x"}
                         for j in range(comments_per)],
        })
    for i in range(tombstones):
        rows.append({"id": f"alpha-t{i}", "title": f"gone {i}",
                     "status": "tombstone", "comments": []})
    return rows


# --------------------------------------------------------------------------- #
# the four axes
# --------------------------------------------------------------------------- #
def test_the_four_axes_are_counted_apart(board):
    """Rows, comments, edges, tombstones -- each from its own source.

    ``dep_reader`` is a separate callable because the export does not carry
    edges. A counter that derived edges from the row count would report 0
    lost on a board that lost all of them.
    """
    seen = {}

    def dep_reader(ids):
        seen["ids"] = list(ids)
        return [{"id": "alpha-0", "dependency_type": "blocks"},
                {"id": "alpha-1", "dependency_type": "parent-child"}]

    counts = mig.count_board(board, _rows(), dep_reader)
    assert counts.issues == 4 and counts.tombstones == 1
    assert counts.comments == 6
    assert counts.edges == 2
    # Tombstones are NOT asked about: a deleted row has no edges to read, and
    # asking would spend a board invocation per deleted issue.
    assert "alpha-t0" not in seen["ids"]


def test_a_lost_tombstone_shows_up_as_a_difference():
    """The acceptance test bites on the axis that actually disappears.

    ``bd import`` skips tombstones silently, so this is the difference a
    real run produces if the second pass is forgotten.
    """
    before = mig.BoardCounts(issues=4, comments=6, edges=2, tombstones=1)
    after = mig.BoardCounts(issues=3, comments=6, edges=2, tombstones=0)
    assert mig.compare(before, after) == {"issues": 1, "comments": 0,
                                          "edges": 0, "tombstones": 1}


def test_an_equal_count_everywhere_is_the_only_pass():
    same = mig.BoardCounts(issues=4, comments=6, edges=2, tombstones=1)
    assert not any(mig.compare(same, same).values())


# --------------------------------------------------------------------------- #
# the plan
# --------------------------------------------------------------------------- #
def test_a_dry_run_names_the_tombstone_loss_and_the_rollback(board, tmp_path):
    plan = mig.plan_migration(
        _ref(board), target_host="127.0.0.1", target_port=3391,
        backup_root=tmp_path / "bak", export_rows=_rows(),
        dep_reader=lambda ids: [])
    assert plan.mode == mig.beads_service.BOARD_EMBEDDED
    assert any("tombstone" in loss for loss in plan.expected_losses), (
        "a board with tombstones must name the loss that bd import causes")
    # The rollback is shown BEFORE approval, and it must not tell the
    # operator to run the command that silently does nothing.
    joined = " ".join(plan.rollback)
    assert "bd config set dolt.shared-server false" in joined
    assert "returns 0 and writes nothing" in joined
    assert plan.backup_dir.endswith("alpha.embedded-3391")


def test_a_board_with_no_tombstones_promises_nothing_it_cannot_keep(board, tmp_path):
    plan = mig.plan_migration(
        _ref(board), target_host="127.0.0.1", target_port=3391,
        backup_root=tmp_path / "bak", export_rows=_rows(tombstones=0),
        dep_reader=lambda ids: [])
    assert plan.expected_losses == []


def test_an_already_migrated_board_is_refused(board, tmp_path):
    (board / "metadata.json").write_text(json.dumps({"dolt_mode": "server"}))
    (board / "config.yaml").write_text("dolt:\n    shared-server: true\n")
    with pytest.raises(mig.MigrationError, match="nothing to migrate"):
        mig.plan_migration(_ref(board), target_host="h", target_port=1,
                           backup_root=tmp_path, export_rows=[],
                           dep_reader=lambda ids: [])


def test_a_mismatched_board_is_refused_before_anything_is_written(board, tmp_path):
    """The third state cannot be migrated: a mover would write both files
    and erase the evidence of which one was wrong (claunch-d4z32)."""
    (board / "metadata.json").write_text(json.dumps({"dolt_mode": "server"}))
    with pytest.raises(mig.MigrationError, match="mixed state"):
        mig.plan_migration(_ref(board), target_host="h", target_port=1,
                           backup_root=tmp_path, export_rows=[],
                           dep_reader=lambda ids: [])


# --------------------------------------------------------------------------- #
# the two mode files
# --------------------------------------------------------------------------- #
def test_the_switch_writes_both_files(board):
    """Production mode: the yaml key AND the metadata copy.

    The port is the MACHINE's, not the argument's -- ``dolt.shared-server:
    true`` means "the shared server", and bd dials 3308 whatever
    ``dolt_server_port`` says (measured). Writing the caller's port here
    would put a number in metadata that bd ignores, which is exactly the
    half-truth this issue exists to remove.
    """
    from claude_launcher import beads_service

    mig.switch_to_server(board, target_host="127.0.0.1", target_port=3391)
    yaml = (board / "config.yaml").read_text()
    meta = json.loads((board / "metadata.json").read_text())
    assert "shared-server: true" in yaml
    assert meta["dolt_mode"] == "server"
    assert meta["dolt_server_port"] == beads_service.SHARED_PORT
    # And the verdict now says server -- from BOTH files, not one.
    assert beads_service.board_board_mode(board) == beads_service.BOARD_SERVER


def test_the_switch_does_not_add_a_second_dolt_block(board):
    """YAML would accept two ``dolt:`` keys by last-wins; bd would not.
    A file that already has the block gets the key inside it."""
    (board / "config.yaml").write_text(
        "# c\ndolt:\n    auto-commit: true\n")
    mig.switch_to_server(board, target_host="h", target_port=1)
    text = (board / "config.yaml").read_text()
    assert text.count("dolt:") == 1, text
    assert "auto-commit: true" in text, "the existing key was dropped"


def test_the_revert_edits_files_and_leaves_the_board_embedded(board):
    mig.switch_to_server(board, target_host="127.0.0.1", target_port=3391)
    mig.revert_to_embedded(board)
    assert "shared-server" not in (board / "config.yaml").read_text()
    meta = json.loads((board / "metadata.json").read_text())
    assert meta["dolt_mode"] == "embedded"
    assert "dolt_server_port" not in meta
    assert beads_service.board_board_mode(board) == beads_service.BOARD_EMBEDDED


# --------------------------------------------------------------------------- #
# backup
# --------------------------------------------------------------------------- #
def test_the_backup_moves_the_directory_whole(tmp_path, board):
    """``mv``, not ``cp``: a copied Dolt store is corrupt."""
    (board / beads_db.DOLT_DIR_NAME).mkdir()
    (board / beads_db.DOLT_DIR_NAME / "chunk").write_text("data")
    moved = []
    mig.backup_board(board, tmp_path / "bak",
                     lambda src, dst: (moved.append((src, dst)),
                                       os.rename(src, dst)))
    assert moved and moved[0][1] == str(tmp_path / "bak")
    assert not (board / beads_db.DOLT_DIR_NAME).exists()
    assert (tmp_path / "bak" / "chunk").read_text() == "data"


def test_an_existing_backup_is_never_overwritten(tmp_path, board):
    (board / beads_db.DOLT_DIR_NAME).mkdir()
    (tmp_path / "bak").mkdir()
    (tmp_path / "bak" / "old").write_text("previous run")
    with pytest.raises(mig.MigrationError, match="refusing to overwrite"):
        mig.backup_board(board, tmp_path / "bak", lambda s, d: None)
    assert (tmp_path / "bak" / "old").read_text() == "previous run"


def test_a_board_with_no_dolt_directory_is_refused(tmp_path, board):
    with pytest.raises(mig.MigrationError, match="no embedded Dolt"):
        mig.backup_board(board, tmp_path / "bak", lambda s, d: None)


# --------------------------------------------------------------------------- #
# the reader forks bd -- with an injected runner
# --------------------------------------------------------------------------- #
def test_the_export_is_read_with_all(tmp_path):
    """``--all``, because the default drops infrastructure beads and
    memories -- a migration that silently loses them is the failure."""
    seen = []

    def runner(argv, cwd, **kw):
        seen.append(argv)
        return 0, json.dumps({"id": "a", "title": "t"}) + "\n", ""

    rows = mig.export_rows(tmp_path, runner=runner)
    assert "--all" in seen[0]
    assert rows == [{"id": "a", "title": "t"}]


def test_the_dependency_reader_chunks_its_calls(tmp_path):
    """One board invocation per ~40 ids: a single call naming all 3489 did
    not finish in 100s (measured on the ``claunch`` board)."""
    calls = []

    def runner(argv, cwd, **kw):
        # [bd, --db, <db>, dep, list] before the ids, and --json after
        calls.append(len(argv) - 6)
        return 0, "[]", ""

    reader = mig.default_dep_reader(tmp_path, runner=runner, chunk=40)
    reader([f"i-{n}" for n in range(85)])
    assert calls == [40, 40, 5], calls


def test_a_failing_board_read_raises_rather_than_counting_zero(tmp_path):
    """A board that cannot be read must not produce a plan that says
    "0 edges": that is the same shape as a successful move that lost them."""
    def runner(argv, cwd, **kw):
        return 1, "", "Error: Dolt server unreachable"

    reader = mig.default_dep_reader(tmp_path, runner=runner)
    with pytest.raises(mig.MigrationError, match="unreachable"):
        reader(["a"])


# --------------------------------------------------------------------------- #
# the two switch targets -- and the trap between them
# --------------------------------------------------------------------------- #
def test_shared_server_mode_does_not_carry_an_address(board):
    """The key means "the machine's server", not "the address in metadata".

    Measured 2026-11-20: a board whose metadata named port 3391 and whose
    yaml carried ``dolt.shared-server: true`` answered
    ``Dolt server unreachable at 127.0.0.1:3308`` -- bd ignored the port it
    had been told and dialled the machine-wide one. So the isolated exercise
    MUST leave the key out; writing it is the production switch only.
    """
    mig.switch_to_server(board, target_host="127.0.0.1", target_port=3391,
                         shared_server=False)
    assert "shared-server" not in (board / "config.yaml").read_text()
    meta = json.loads((board / "metadata.json").read_text())
    assert meta["dolt_mode"] == "server" and meta["dolt_server_port"] == 3391
    # And the board verdict says MISMATCH, which is correct and worth
    # stating: an address-mode board is not on the machine's shared server,
    # and claunch's predicate is deliberately about that server. The
    # isolated exercise therefore proves the MOVE, never the shared-server
    # end state -- that is what production runs on the machine address.
    assert beads_service.board_board_mode(board) == beads_service.BOARD_MODE_MISMATCH


def test_the_production_switch_writes_the_key_the_machine_server_needs(board):
    mig.switch_to_server(board, target_host="127.0.0.1", target_port=3308,
                         shared_server=True)
    assert "shared-server: true" in (board / "config.yaml").read_text()


def test_switching_back_and_forth_leaves_one_key_not_two(board):
    """The isolated switch must remove a key an earlier production run wrote;
    two ``dolt:`` blocks is a file bd and YAML read differently."""
    mig.switch_to_server(board, target_host="h", target_port=3308,
                         shared_server=True)
    mig.switch_to_server(board, target_host="127.0.0.1", target_port=3391,
                         shared_server=False)
    text = (board / "config.yaml").read_text()
    assert "shared-server" not in text
    assert text.count("dolt:") == 0


def test_a_refused_init_does_not_leave_a_board_that_looks_present(
        tmp_path, board):
    """bd init leaves an empty ``beads.db`` DIRECTORY when it refuses.

    ``BoardRef.exists()`` counts that directory as a board (it must -- a
    healthy Dolt board has no ``beads.db`` *file*), so after a refused init
    the workspace answers "no beads database found" while looking present.
    Measured 2026-11-20 on a project-identity mismatch, with the real data
    already moved to the backup: an operator would have no board to revert
    TO. The cleanup is what keeps the revert path reachable.
    """
    db = board / "beads.db"

    def runner(argv, cwd, **kw):
        db.mkdir(parents=True, exist_ok=True)   # what bd init leaves
        return 1, "", "Error: PROJECT IDENTITY MISMATCH -- refusing"

    with pytest.raises(mig.MigrationError, match="IDENTITY MISMATCH"):
        mig.import_into_server(board, tmp_path / "e.jsonl",
                               target_host="h", target_port=1, runner=runner)
    assert not db.exists(), "a refused init left a board shell behind"


def test_a_refused_init_never_deletes_a_populated_directory(tmp_path, board):
    """The guard that keeps the cleanup from being a data-loss bug.

    A ``beads.db`` with anything inside is not an empty shell, and a
    migration tool that deletes one is worse than the failure it is
    cleaning up after.
    """
    db = board / "beads.db"
    db.mkdir(parents=True)
    (db / "precious").write_text("rows")

    def runner(argv, cwd, **kw):
        return 1, "", "Error: refused"

    with pytest.raises(mig.MigrationError):
        mig.import_into_server(board, tmp_path / "e.jsonl",
                               target_host="h", target_port=1, runner=runner)
    assert (db / "precious").read_text() == "rows"


def test_the_cleanup_uses_rmdir_so_a_concurrent_write_cannot_be_lost(
        tmp_path, board, monkeypatch):
    """**rmdir, not rmtree.** A racy emptiness check must not be able to
    delete a file another process wrote between the check and the call.

    This pins the MECHANISM, not the outcome: a test that only asserted
    "the empty directory is gone" passes with either call. It watches for
    ``shutil.rmtree`` -- the call that would delete a populated directory --
    while a concurrent writer drops a file in.
    """
    import shutil

    db = board / "beads.db"

    def runner(argv, cwd, **kw):
        db.mkdir(parents=True, exist_ok=True)
        (db / "raced").write_text("written by another bd")
        return 1, "", "Error: refused"

    def forbidden(*a, **k):  # pragma: no cover -- reaching this is the failure
        raise AssertionError("rmtree reached a directory cleanup")

    monkeypatch.setattr(shutil, "rmtree", forbidden)
    with pytest.raises(mig.MigrationError):
        mig.import_into_server(board, tmp_path / "e.jsonl",
                               target_host="h", target_port=1, runner=runner)
    # rmdir refused because the directory is not empty, so the raced file
    # survived -- which is the whole point.
    assert (db / "raced").read_text() == "written by another bd"


# --------------------------------------------------------------------------- #
# address mode is not an operator path
# --------------------------------------------------------------------------- #
def test_the_migrate_command_has_no_address_flag():
    """**A second way to say where a board goes would break the invariant.**

    claunch creates and migrates boards onto ONE target: this machine's
    shared server. ``--server-host``/``--server-port`` were on the first
    draft of ``migrate_command`` and were removed (user decision 2026-11-20
    21:52): with them, "every board is on the shared server" becomes a claim
    about two spellings, and the isolated exercise gets an operator-facing
    door it was never meant to have.

    Asserted by driving the real parser rather than by grepping the source:
    a flag that exists but is silently ignored would pass a source grep.
    ``migrate_command`` folds argparse's ``SystemExit`` into a return code
    (the CLI's other verbs do the same), so the refusal is a non-zero
    RETURN, not an exception.
    """
    assert mig.cli_beads.migrate_command(
        ["alpha", "--dry-run", "--server-port", "3391"]) != 0
    assert mig.cli_beads.migrate_command(
        ["alpha", "--dry-run", "--server-host", "127.0.0.1"]) != 0


def test_the_migration_target_is_the_machines_shared_server():
    """The one target, named from the module that owns it -- not a literal
    typed a second time in the CLI."""
    import inspect

    source = inspect.getsource(mig.cli_beads.migrate_command)
    assert "beads_service.SHARED_HOST" in source
    assert "beads_service.SHARED_PORT" in source
    assert '"127.0.0.1"' not in source
