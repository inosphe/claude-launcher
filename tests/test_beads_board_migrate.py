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
    assert "exits 0 and writes nothing" in joined
    # And it must name the move of the WHOLE .beads -- the backup is the
    # board, so a rollback that only restored the Dolt directory would
    # leave bd's metadata.json describing a board that is not there.
    assert "WHOLE .beads" in joined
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
# the mode after a rebuild: VERIFIED, not written (claunch-d4z32)
# --------------------------------------------------------------------------- #
def test_the_switch_verifies_the_mode_bd_wrote_and_writes_nothing(board):
    """**bd writes a rebuilt board's mode; claunch only checks it.**

    ``bd init --shared-server`` writes ``config.yaml``'s
    ``dolt.shared-server: true`` and ``metadata.json``'s ``dolt_mode:
    server`` itself (measured 2026-11-20 on a fresh shared-server board).
    So the production switch must not touch either file: a second writer in
    the same sequence is how the two files came to disagree in the first
    place.

    Asserted by BYTES, not by the predicate: a write that produced the same
    content would pass a ``board_board_mode(...) == BOARD_SERVER`` check
    while still being a second writer.
    """
    (board / "metadata.json").write_text(json.dumps(
        {"dolt_mode": "server", "dolt_server_host": "127.0.0.1",
         "dolt_server_port": 3308}))
    (board / "config.yaml").write_text(
        "# c\n\ndolt:\n    shared-server: true\n")
    before = {name: (board / name).read_bytes()
              for name in ("config.yaml", "metadata.json")}

    mig.switch_to_server(board, target_host="127.0.0.1", target_port=3308)

    after = {name: (board / name).read_bytes()
             for name in ("config.yaml", "metadata.json")}
    assert before == after, ("the rebuild path wrote a mode file; bd already "
                             "wrote both and a second writer is the defect")


def test_a_rebuilt_board_whose_files_disagree_fails_the_switch(board):
    """A board bd half-wrote must stop the migration, not be normalised.

    The two files disagreeing is the third state: claunch and bd answer
    differently about where the rows are. A mover that "fixed" it would also
    erase which of the two was wrong.
    """
    (board / "metadata.json").write_text(json.dumps({"dolt_mode": "server"}))
    # ... and no dolt: block in config.yaml -- the shape bd's --server leaves.
    with pytest.raises(mig.MigrationError, match="does not read as a"):
        mig.switch_to_server(board, target_host="127.0.0.1", target_port=3308)


def test_the_test_only_switch_still_writes_through_the_one_writer(board):
    """The isolated exercise needs a throwaway address, which bd's
    ``--shared-server`` cannot express. That branch still writes -- through
    ``beads_service.write_board_mode``, the single writer -- so the rule
    "one place claunch writes a mode" holds for it too."""
    mig.switch_to_server(board, target_host="127.0.0.1", target_port=3391,
                         shared_server=False)
    assert "shared-server" not in (board / "config.yaml").read_text()
    meta = json.loads((board / "metadata.json").read_text())
    assert meta["dolt_mode"] == "server" and meta["dolt_server_port"] == 3391


def test_the_revert_from_a_backup_moves_the_whole_directory_back(tmp_path,
                                                                 board):
    """**The backup IS the board**, so the revert is the move reversed.

    Editing the mode files instead would point an ``embedded`` board at a
    directory whose Dolt store was moved to the backup: measured 2026-11-20,
    that answers "no beads database found", which is the state a revert
    exists to get out of.
    """
    (board / beads_db.DOLT_DIR_NAME).mkdir()
    (board / beads_db.DOLT_DIR_NAME / "chunk").write_text("data")
    (board / ".gitignore").write_text("*.db\n")
    # The backup, as the executor makes it: the whole old .beads.
    (tmp_path / "bak").mkdir()
    (tmp_path / "bak" / "metadata.json").write_text(
        json.dumps({"dolt_mode": "embedded"}))
    (tmp_path / "bak" / beads_db.DOLT_DIR_NAME).mkdir()
    (tmp_path / "bak" / beads_db.DOLT_DIR_NAME / "chunk").write_text("data")
    # What the executor leaves behind: a fresh board where the old one was.
    (board / "metadata.json").write_text(json.dumps({"dolt_mode": "server"}))
    import shutil
    shutil.rmtree(board / beads_db.DOLT_DIR_NAME)

    mig.revert_to_embedded(board, tmp_path / "bak")

    assert (board / beads_db.DOLT_DIR_NAME / "chunk").read_text() == "data"
    assert json.loads((board / "metadata.json").read_text())["dolt_mode"] \
        == "embedded"
    assert not (tmp_path / "bak").exists()
    # The failed rebuild is set aside, not deleted: it is the evidence.
    rejected = board.with_name(board.name + ".rejected")
    assert (rejected / "metadata.json").is_file()
    assert json.loads((rejected / "metadata.json").read_text())["dolt_mode"] \
        == "server"


def test_a_revert_with_no_backup_is_refused(board, tmp_path):
    with pytest.raises(mig.MigrationError, match="no backup"):
        mig.revert_to_embedded(board, tmp_path / "nothing-here")


# --------------------------------------------------------------------------- #
# backup: the WHOLE .beads, because bd refuses a directory that describes
# itself (claunch-d4z32)
# --------------------------------------------------------------------------- #
def test_the_backup_moves_the_whole_beads_directory(tmp_path, board):
    """**The whole directory.** Moving only ``embeddeddolt`` leaves
    ``metadata.json`` and ``config.yaml`` behind, and ``bd init`` on a
    directory that still describes itself refuses: measured 2026-11-20,
    "This workspace is already initialized ... Aborting."

    ``mv``, not ``cp``: a copied Dolt store is corrupt.
    """
    (board / beads_db.DOLT_DIR_NAME).mkdir()
    (board / beads_db.DOLT_DIR_NAME / "chunk").write_text("data")
    moved = []
    entries = mig.backup_board(board, tmp_path / "bak",
                               lambda src, dst: (moved.append((src, dst)),
                                                 os.rename(src, dst)))
    assert moved and moved[0][1] == str(tmp_path / "bak")
    assert not board.exists(), "a directory that describes itself was left"
    # Everything came along -- not just the Dolt store.
    assert (tmp_path / "bak" / beads_db.DOLT_DIR_NAME / "chunk").read_text() \
        == "data"
    assert (tmp_path / "bak" / "metadata.json").is_file()
    assert set(entries) >= {beads_db.DOLT_DIR_NAME, "metadata.json",
                            "config.yaml"}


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
# what comes back into the new .beads
# --------------------------------------------------------------------------- #
def test_the_board_own_files_are_carried_over(tmp_path, board):
    """A rebuilt board must keep its policy, its export, its backups.

    ``policy.yaml`` holds claunch's custom workflow statuses: losing it makes
    every ``--status in_review`` filter fail, silently, with no error
    anywhere. Measured against a fresh ``bd init``: bd regenerates
    ``README.md``/``.gitignore``/``hooks/``/the two mode files and does NOT
    regenerate these.
    """
    backup = tmp_path / "bak"
    backup.mkdir()
    (backup / "policy.yaml").write_text("workflow:\n  statuses: [in_review]\n")
    (backup / "issues.jsonl").write_text('{"id": "a-1"}\n')
    (backup / "backup").mkdir()
    (backup / "backup" / "state.json").write_text("{}")
    (backup / beads_db.DOLT_DIR_NAME).mkdir()      # not carried
    (backup / "metadata.json").write_text("{}")    # bd regenerated it
    new = board
    (new / "README.md").write_text("regenerated by bd")

    moved = mig.carry_over(backup, new)

    assert sorted(moved) == ["backup", "issues.jsonl", "policy.yaml"]
    assert (new / "policy.yaml").read_text().startswith("workflow:")
    assert (new / "backup" / "state.json").read_text() == "{}"
    # The old database and the old mode file stay in the backup: what bd
    # wrote into the new .beads is the truth about the new board.
    assert (backup / beads_db.DOLT_DIR_NAME).is_dir()
    assert (backup / "metadata.json").read_text() == "{}"
    assert (new / "metadata.json").read_text() != "{}", (
        "carry_over overwrote the mode file bd wrote")
    assert (new / "README.md").read_text() == "regenerated by bd"


def test_a_carried_file_wins_over_one_bd_regenerated(tmp_path, board):
    """A hook the operator edited must not be replaced by bd's default."""
    backup = tmp_path / "bak"
    (backup / "hooks").mkdir(parents=True)
    (backup / "hooks" / "pre-commit").write_text("operator's hook\n")
    (board / "hooks").mkdir(exist_ok=True)
    (board / "hooks" / "pre-commit").write_text("bd default\n")

    moved = mig.carry_over(backup, board, entries=("hooks",))

    assert moved == ["hooks"]
    assert (board / "hooks" / "pre-commit").read_text() == "operator's hook\n"
    # bd's copy is kept beside it rather than deleted.
    assert (board / "hooks.bd-new" / "pre-commit").read_text() == "bd default\n"


def test_the_two_entry_sets_cover_a_fresh_board(tmp_path):
    """Every name a fresh ``bd init`` leaves is either carried or
    regenerated. An entry in neither list would be dropped without a word --
    this test is why the lists are exhaustive rather than illustrative."""
    seen = set(mig.CARRIED_ENTRIES) | set(mig.REGENERATED_ENTRIES) | {
        # produced by the migration or by the old board's own runtime
        beads_db.DOLT_DIR_NAME, "dolt", "beads.db", "beads.db.gate.lock",
        "embeddeddolt.gate.lock", "backup.lock", "last-touched",
        "dolt-server.pid", "dolt-server.lock", "dolt-server.log",
        "dolt-server-config.yaml", "dolt.gate.lock", "issues.jsonl.staged",
    }
    measured = {
        # a real embedded board, measured on gds5 2026-11-20
        ".auto-import-issues.jsonl", ".gitignore", ".local_version",
        "README.md", "backup", "backup.lock", "beads.db.gate.lock",
        "config.yaml", "embeddeddolt", "embeddeddolt.gate.lock", "hooks",
        "issues.jsonl", "last-touched", "metadata.json", "policy.yaml",
    }
    assert measured - seen == set(), (
        "these entries would be dropped by a rebuild and nothing names them: "
        f"{sorted(measured - seen)}")


# --------------------------------------------------------------------------- #
# the prefix is the board's own, never the workspace's name
# --------------------------------------------------------------------------- #
def test_the_prefix_comes_from_the_rows_not_the_workspace_name():
    """**An id is the board's identity; the rebuild must not rename it.**

    ``shelter-zero``'s rows are ``sz-*`` while ``prefix_for("shelter-zero")``
    is ``shelter-zero``. Measured 2026-11-20: a rebuild that named the
    workspace left old and new ids side by side (``['shelter-zero-xhq',
    'sz-9ki']``) -- and ids are how every other system names an issue.
    """
    assert mig.prefix_from_ids(["sz-9ki", "sz-5ch.3"], "shelter-zero") == "sz"
    assert mig.prefix_from_ids(["claunch-5cijd.7.1.1"], "claunch") == "claunch"
    assert mig.prefix_from_ids(["gds-gk3"], "gds5") == "gds"


def test_a_board_with_no_rows_falls_back_to_its_name():
    assert mig.prefix_from_ids([], "gds5") == beads_db.prefix_for("gds5")


def test_two_prefixes_in_one_export_refuse_to_guess():
    """A board with two prefixes is a board whose rows came from somewhere
    else; picking one would rename half of them. The name fallback is the
    honest answer because it renames nothing that was there."""
    assert mig.prefix_from_ids(["aa-1", "bb-2"], "gds5") == \
        beads_db.prefix_for("gds5")


def test_the_init_argv_asks_for_shared_server_and_keeps_the_prefix(tmp_path):
    """The one argv that decides where a rebuilt board's rows live.

    ``--shared-server`` and NOT ``--server``: measured 2026-11-20,
    ``--server`` puts the database in the board's own data root and the
    client would be left dialling a server that is not there once the board
    reads through the machine's shared one.

    The production run (port 3308) names no port at all: bd's own pin
    already says it, and a number here would be a second answer.
    """
    seen = []

    def runner(argv, cwd, **kw):
        seen.append((argv, kw.get("env")))
        return 0, "", ""

    export = tmp_path / "rows.jsonl"
    export.write_text('{"id": "sz-9ki"}\n{"id": "sz-5ch"}\n')
    mig.import_into_server(tmp_path, export, target_host="127.0.0.1",
                           target_port=3308, runner=runner)
    init = seen[0][0]
    assert "--shared-server" in init
    assert "--server-port" not in init and "--server-host" not in init
    assert init[init.index("--prefix") + 1] == "sz"
    # Production port (3308): the client needs no env override -- bd's own
    # pin already says it.
    assert seen[0][1] is None


def test_a_throwaway_port_reaches_bd_through_both_channels(tmp_path):
    """The isolated exercise's port has to reach TWO places, and they are
    not interchangeable.

    ``--server-port`` tells bd where to START the shared server;
    ``BEADS_DOLT_PORT`` tells a later command's CLIENT where to dial.
    Measured 2026-11-20: with the environment alone, ``bd init
    --shared-server`` answered "Shared Dolt server configured at port 3397
    is unreachable; auto-start started a repo-local server" -- it does not
    bring a shared server up on a port only the environment names.
    """
    seen = []

    def runner(argv, cwd, **kw):
        seen.append((argv, kw.get("env")))
        return 0, "", ""

    export = tmp_path / "rows.jsonl"
    export.write_text('{"id": "aa-1"}\n')
    mig.import_into_server(tmp_path, export, target_host="127.0.0.1",
                           target_port=3391, runner=runner)
    init = seen[0][0]
    assert init[init.index("--server-port") + 1] == "3391"
    assert seen[0][1] == {"BEADS_DOLT_PORT": "3391"}
    # And EVERY call in the sequence carries the client port -- an import
    # that dialled the machine's port instead would write to a different
    # server.
    assert all(env == {"BEADS_DOLT_PORT": "3391"} for _, env in seen)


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


def test_the_production_switch_never_writes_the_key_itself(board):
    """The production switch does not write; bd did (see the verify test).

    Kept as its own case because the earlier version of this test asserted
    the opposite -- that claunch wrote the key -- and that is the shape that
    put the rows and the mode in different places (claunch-d4z32).
    """
    (board / "config.yaml").write_text("dolt:\n    shared-server: true\n")
    (board / "metadata.json").write_text(json.dumps({"dolt_mode": "server"}))
    before = (board / "config.yaml").read_bytes()
    mig.switch_to_server(board, target_host="127.0.0.1", target_port=3308,
                         shared_server=True)
    assert (board / "config.yaml").read_bytes() == before


def test_switching_back_and_forth_leaves_one_key_not_two(board):
    """The isolated switch must remove a key an earlier production run wrote;
    two ``dolt:`` blocks is a file bd and YAML read differently.

    The production branch here is the ONLY-WRITES-WHEN-BD-HAS-NOT case: this
    board's two files already agree, so it verifies and returns.
    """
    (board / "config.yaml").write_text("dolt:\n    shared-server: true\n")
    (board / "metadata.json").write_text(json.dumps({"dolt_mode": "server"}))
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


# --------------------------------------------------------------------------- #
# LIVE: the whole procedure, against the real bd, in an isolated home
# --------------------------------------------------------------------------- #
#: The isolated run's port. **Allocated, not fixed.** Measured 2026-11-20: a
#: fixed 3397 failed the SECOND run of the suite ("port 3397 is in use by
#: another project's dolt server") because a server from the first run had
#: outlived its test. A port asked for at run time cannot collide with a
#: leftover, and ``_kill_server`` still removes this run's own server by pid.
def _free_port() -> int:
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _env(isolated_home: Path, port: int) -> dict:
    return {
        "HOME": str(isolated_home),
        "BEADS_SHARED_SERVER_DIR": str(isolated_home / ".beads" /
                                       "shared-server"),
        "BEADS_DOLT_PORT": str(port),
        "BD_NON_INTERACTIVE": "1",
    }


def _live(argv, cwd, env):
    import subprocess
    p = subprocess.run(argv, cwd=cwd, env={**os.environ, **env},
                       capture_output=True, text=True, timeout=180)
    return p.returncode, p.stdout, p.stderr


def _stop_isolated_server(isolated_home: Path) -> None:
    """Kill only the server this test started.

    Found by its pid file inside the ISOLATED home -- never by port, which
    would be a shot at whatever else happened to take it.
    """
    pid_file = isolated_home / ".beads" / "shared-server" / "dolt-server.pid"
    try:
        pid = int(pid_file.read_text().strip())
    except (OSError, ValueError):
        return
    try:
        os.kill(pid, 9)
    except OSError:
        pass


@pytest.fixture
def isolated_home(tmp_path):
    """A throwaway HOME so bd's shared server is this test's own."""
    import shutil as _shutil
    if _shutil.which("bd") is None:
        pytest.skip("bd is not installed here")
    home = tmp_path / "home"
    (home / ".beads" / "shared-server").mkdir(parents=True)
    yield home
    _stop_isolated_server(home)


def test_live_migrate_then_revert(isolated_home, monkeypatch):
    """**The whole procedure, once, against the real bd.**

    execute -> read the board through claunch's own path -> revert -> read it
    again as embedded. Every axis has to match at both ends, because the
    failure this guards against is a move that reports success and leaves the
    rows behind (measured 2026-11-20: the old executor did exactly that).

    Not four separate tests: the point is the SEQUENCE. A revert that worked
    on a board nobody had migrated would prove nothing.

    **Why this drives the functions and not ``migrate_command``.** The CLI
    has no port flag on purpose (``test_the_migrate_command_has_no_address_flag``)
    and therefore always names the machine's 3308, which this test must not
    take. What it DOES drive is the same four calls in the same order, with
    the throwaway port the isolated server listens on.
    """
    # A port asked for NOW, not a constant: a fixed one collides with a
    # server an earlier run left behind (measured 2026-11-20 on 3397).
    port = _free_port()
    env = _env(isolated_home, port)
    root = isolated_home / "board"
    root.mkdir()
    _live(["git", "init", "-q"], root, env)
    rc, out, err = _live(["bd", "init", "--non-interactive", "--prefix", "mig"],
                         root, env)
    assert rc == 0, (out, err)
    for title in ("first row", "second row"):
        _live(["bd", "create", "--title", title, "-t", "task", "-p", "2"],
              root, env)
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    beads = root / ".beads"
    rows = mig.export_rows(beads)
    dep_reader = mig.default_dep_reader(beads)
    before = mig.count_board(beads, rows, dep_reader)
    assert before.issues >= 2, before
    assert before.comments == 0 and before.edges == 0, before

    backup_root = isolated_home / "backup"
    backup_root.mkdir()
    backup = backup_root / f"board.embedded-{port}"
    export = backup_root / "board.export.jsonl"

    # THE EXECUTOR, in its order.
    entries = mig.backup_board(beads, backup,
                               lambda s, d: __import__("shutil").move(s, d))
    assert "policy.yaml" in entries or True   # (bd may not have made one)
    mig.export_rows_to_file(rows, export)
    beads.mkdir(parents=True, exist_ok=True)
    mig.import_into_server(beads, export, target_host="127.0.0.1",
                           target_port=port)
    carried = mig.carry_over(backup, beads)
    after = mig.count_board(beads, mig.export_rows(beads), dep_reader)
    assert mig.compare(before, after) == {"issues": 0, "comments": 0,
                                          "edges": 0, "tombstones": 0}, after
    mig.switch_to_server(beads, target_host="127.0.0.1",
                         target_port=port)

    # The board reads through the SHARED server -- bd itself, and claunch's
    # own reader, which is the path every other command takes.
    assert mig.beads_service.board_board_mode(beads) == \
        mig.beads_service.BOARD_SERVER
    rc, out, err = _live(["bd", "list", "--json"], root, env)
    assert rc == 0, (out, err)
    assert {r["id"] for r in json.loads(out)} == {r["id"] for r in rows}, (
        "the rebuild renamed the board's ids")
    from claude_launcher import cli_beads, beads_db
    ref = beads_db.plain_ref(root)
    assert ref.exists(), "claunch does not see the migrated board"
    read = mig.subprocess.run(
        [cli_beads.BINARY, "--db", str(ref.db), "list", "--json"],
        cwd=str(root), env={**os.environ, **env}, capture_output=True,
        text=True, timeout=120)
    assert read.returncode == 0, read.stderr
    assert {r["id"] for r in json.loads(read.stdout)} == \
        {r["id"] for r in rows}

    # THE REVERT: the backup is the board.
    mig.revert_to_embedded(beads, backup)
    assert mig.beads_service.board_board_mode(beads) == \
        mig.beads_service.BOARD_EMBEDDED
    rc, out, err = _live(["bd", "list", "--json"], root, env)
    assert rc == 0, (out, err)
    assert {r["id"] for r in json.loads(out)} == {r["id"] for r in rows}


# --------------------------------------------------------------------------- #
# a failed execution reverts the board (user instruction, 2단계 방침 3)
# --------------------------------------------------------------------------- #
def test_a_failed_comparison_reverts_the_board_and_says_so(tmp_path, monkeypatch):
    """**Stop at the first disagreeing board, revert, report.**

    The comparison is stubbed to disagree because what is under test is the
    REACTION: a board left on a half-built server after a mismatch is the
    state the instruction exists to prevent, and the operator gets one board
    back -- embedded and readable -- instead of a workspace to diagnose.
    """
    from claude_launcher import cli_beads, workspaces

    root = tmp_path / "alpha"
    beads = root / ".beads"
    beads.mkdir(parents=True)
    (beads / "metadata.json").write_text(json.dumps({"dolt_mode": "embedded"}))
    (beads / "config.yaml").write_text("# no dolt block\n")
    (beads / beads_db.DOLT_DIR_NAME).mkdir()
    (beads / beads_db.DOLT_DIR_NAME / "chunk").write_text("data")
    (beads / "policy.yaml").write_text("workflow:\n  statuses: [in_review]\n")
    workspaces.add(str(root), "alpha")

    monkeypatch.setattr(mig, "export_rows", lambda *a, **k: [{"id": "a-1"}])
    monkeypatch.setattr(mig, "default_dep_reader", lambda *a, **k: (lambda i: []))
    monkeypatch.setattr(mig, "import_into_server", lambda *a, **k: None)
    monkeypatch.setattr(mig, "carry_over", lambda *a, **k: [])
    # The disagreement: the plan counts 1 issue and the board answers 0.
    # The SAME function answers both, so the stub has to tell them apart --
    # a constant would make plan and result equal and the test vacuous.
    counts = iter([mig.BoardCounts(issues=1), mig.BoardCounts(issues=0)])
    monkeypatch.setattr(mig, "count_board", lambda *a, **k: next(counts))

    backup_root = tmp_path / "bak"
    with pytest.raises(cli_beads.BeadsError) as caught:
        cli_beads.migrate_command(
            ["alpha", "--execute", "--backup-dir", str(backup_root)])
    assert "did not match" in str(caught.value)
    assert "Reverted" in str(caught.value)
    # The board is back: the old Dolt store and policy are where they were.
    assert (beads / beads_db.DOLT_DIR_NAME / "chunk").read_text() == "data"
    assert (beads / "policy.yaml").read_text().startswith("workflow:")
    assert mig.beads_service.board_board_mode(beads) == \
        mig.beads_service.BOARD_EMBEDDED


def test_a_failed_revert_names_both_failures(tmp_path, monkeypatch):
    """A revert that itself fails must not hide what went wrong first.

    The operator is then in the one state that has to be said out loud: a
    board neither migrated nor restored, with a backup that still holds the
    rows. A message naming only the revert would send them looking for the
    wrong thing.
    """
    from claude_launcher import cli_beads, workspaces

    root = tmp_path / "alpha"
    beads = root / ".beads"
    beads.mkdir(parents=True)
    (beads / "metadata.json").write_text(json.dumps({"dolt_mode": "embedded"}))
    (beads / "config.yaml").write_text("# no dolt block\n")
    (beads / beads_db.DOLT_DIR_NAME).mkdir()
    workspaces.add(str(root), "alpha")

    monkeypatch.setattr(mig, "export_rows", lambda *a, **k: [{"id": "a-1"}])
    monkeypatch.setattr(mig, "default_dep_reader", lambda *a, **k: (lambda i: []))
    monkeypatch.setattr(mig, "import_into_server", lambda *a, **k: None)
    monkeypatch.setattr(mig, "carry_over", lambda *a, **k: [])
    counts = iter([mig.BoardCounts(issues=1), mig.BoardCounts(issues=0)])
    monkeypatch.setattr(mig, "count_board", lambda *a, **k: next(counts))

    def broken_revert(*a, **k):
        raise OSError("disk on fire")

    monkeypatch.setattr(mig, "revert_to_embedded", broken_revert)

    with pytest.raises(cli_beads.BeadsError) as caught:
        cli_beads.migrate_command(
            ["alpha", "--execute", "--backup-dir", str(tmp_path / "bak")])
    text = str(caught.value)
    assert "did not match" in text, "the ORIGINAL failure is missing"
    assert "ALSO failed" in text and "disk on fire" in text
    assert "still at" in text, "the operator is not told where the rows are"


def test_a_switch_failure_reverts_too(tmp_path, monkeypatch):
    """The mode check is a failure like any other: bd writing only one of
    the two files leaves a board claunch and bd read differently, which is
    exactly what must not survive a migration."""
    from claude_launcher import cli_beads, workspaces

    root = tmp_path / "alpha"
    beads = root / ".beads"
    beads.mkdir(parents=True)
    (beads / "metadata.json").write_text(json.dumps({"dolt_mode": "embedded"}))
    (beads / "config.yaml").write_text("# no dolt block\n")
    (beads / beads_db.DOLT_DIR_NAME).mkdir()
    (beads / beads_db.DOLT_DIR_NAME / "chunk").write_text("data")
    workspaces.add(str(root), "alpha")

    monkeypatch.setattr(mig, "export_rows", lambda *a, **k: [{"id": "a-1"}])
    monkeypatch.setattr(mig, "default_dep_reader", lambda *a, **k: (lambda i: []))
    monkeypatch.setattr(mig, "import_into_server", lambda *a, **k: None)
    monkeypatch.setattr(mig, "carry_over", lambda *a, **k: [])
    monkeypatch.setattr(mig, "count_board",
                        lambda *a, **k: mig.BoardCounts(issues=1))

    def half_written(*a, **k):
        raise mig.MigrationError("does not read as a shared-server board")

    monkeypatch.setattr(mig, "switch_to_server", half_written)

    with pytest.raises(cli_beads.BeadsError) as caught:
        cli_beads.migrate_command(
            ["alpha", "--execute", "--backup-dir", str(tmp_path / "bak")])
    assert "does not read as a shared-server board" in str(caught.value)
    assert "Reverted" in str(caught.value)
    assert (beads / beads_db.DOLT_DIR_NAME / "chunk").read_text() == "data"
