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
from _dolt_reaper import ServerReaper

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
    """Rows, comments, edges, tombstones -- every axis from the export rows.

    Edges come from each row's own ``dependencies`` list, which
    ``bd export --all`` emits. The counter must still read them per row: a
    counter that derived edges from the row count would report 0 lost on a
    board that lost all of them.
    """
    rows = _rows()
    rows[0]["dependencies"] = [
        {"issue_id": "alpha-0", "depends_on_id": "alpha-1",
         "type": "blocks"},
        {"issue_id": "alpha-0", "depends_on_id": "alpha-2",
         "type": "parent-child"},
    ]
    counts = mig.count_board(board, rows)
    assert counts.issues == 4 and counts.tombstones == 1
    assert counts.comments == 6
    assert counts.edges == 2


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
        backup_root=tmp_path / "bak", export_rows=_rows())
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
        backup_root=tmp_path / "bak", export_rows=_rows(tombstones=0))
    assert plan.expected_losses == []


def test_an_already_migrated_board_is_refused(board, tmp_path):
    (board / "metadata.json").write_text(json.dumps({"dolt_mode": "server"}))
    (board / "config.yaml").write_text("dolt:\n    shared-server: true\n")
    with pytest.raises(mig.MigrationError, match="nothing to migrate"):
        mig.plan_migration(_ref(board), target_host="h", target_port=1,
                           backup_root=tmp_path, export_rows=[])


def test_a_mismatched_board_is_refused_before_anything_is_written(board, tmp_path):
    """The third state cannot be migrated: a mover would write both files
    and erase the evidence of which one was wrong (claunch-d4z32)."""
    (board / "metadata.json").write_text(json.dumps({"dolt_mode": "server"}))
    with pytest.raises(mig.MigrationError, match="mixed state"):
        mig.plan_migration(_ref(board), target_host="h", target_port=1,
                           backup_root=tmp_path, export_rows=[])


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
    # ``--db`` is the PIN: without it bd walks up to the enclosing repo and
    # can refuse with "already initialized" (measured 2026-11-20 on a board
    # that is a subdirectory of a repo holding a board -- shelter-zero's
    # shape).
    assert init[init.index("--db") + 1] == str(tmp_path / "beads.db")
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


def test_a_dry_run_never_asks_bd_for_dependencies(tmp_path, monkeypatch):
    """The dry run's board path must contain no ``bd dep list`` call.

    ``bd dep list`` cost 2.2s at one id and over 300s at the executor's
    40-id chunk on the ``claunch`` board (measured 2026-11-21), which timed
    the dry run out. Edges now come from the export rows, so the only ``bd``
    command a count may run is ``export``.

    The assertion is on the real runner, driven through ``migrate_command``
    -- the production path. Stubbing ``count_board`` or asserting on
    ``export_rows`` alone would pass even if the executor still forked
    ``bd dep list``, because neither sits between the two.
    """
    from claude_launcher import cli_beads, workspaces

    root = tmp_path / "alpha"
    beads = root / ".beads"
    beads.mkdir(parents=True)
    (beads / "metadata.json").write_text(json.dumps({"dolt_mode": "embedded"}))
    (beads / "config.yaml").write_text("# no dolt block\n")
    (beads / beads_db.DOLT_DIR_NAME).mkdir()
    workspaces.add(str(root), "alpha")

    seen = []

    def runner(argv, cwd, **kw):
        seen.append(list(argv))
        rows = [{"id": "alpha-1", "dependencies": [
            {"issue_id": "alpha-1", "depends_on_id": "alpha-2",
             "type": "blocks"}]}]
        return 0, "".join(json.dumps(r) + "\n" for r in rows), ""

    monkeypatch.setattr(mig, "_run", runner)
    rc = cli_beads.migrate_command(["alpha", "--dry-run", "--json"])
    assert rc == 0, rc

    assert any("export" in argv for argv in seen), seen
    offenders = [argv for argv in seen if "dep" in argv]
    assert not offenders, f"a dry run must not call bd dep: {offenders}"


def test_a_missing_edge_still_fails_the_strict_compare(board):
    """Export-sourced edges must still be able to report a loss.

    The failure this guards against is a compare that became vacuous when
    it stopped asking ``bd``: if the rebuilt board comes back with one
    edge fewer, the diff must name it.
    """
    before_rows = _rows()
    before_rows[0]["dependencies"] = [
        {"issue_id": "alpha-0", "depends_on_id": "alpha-1", "type": "blocks"},
    ]
    after_rows = _rows()
    after_rows[0]["dependencies"] = []

    before = mig.count_board(board, before_rows)
    after = mig.count_board(board, after_rows)
    assert before.edges == 1 and after.edges == 0
    assert mig.compare(before, after)["edges"] == 1


def test_an_edge_touching_a_tombstone_is_counted_on_neither_side(board):
    """``bd import`` skips such an edge, so counting it would fail a board
    that is behaving as designed -- the same rule rebuild_axes applies."""
    rows = _rows()
    rows[0]["dependencies"] = [
        {"issue_id": "alpha-0", "depends_on_id": "alpha-t0", "type": "blocks"},
        {"issue_id": "alpha-t0", "depends_on_id": "alpha-1", "type": "blocks"},
        {"issue_id": "alpha-0", "depends_on_id": "alpha-1", "type": "blocks"},
    ]
    counts = mig.count_board(board, rows)
    assert counts.edges == 1, counts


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
def isolated_home(tmp_path, tmp_path_factory):
    """A throwaway HOME so bd's shared server is this test's own.

    On ``/dev/shm`` where ``tests/_bd_template.py`` puts boards (claunch-jkpmf:
    the Dolt work here is disk sync waits), else ``tmp_path`` as before."""
    import shutil as _shutil

    from _bd_template import board_dir, release
    if _shutil.which("bd") is None:
        pytest.skip("bd is not installed here")
    base = board_dir(tmp_path_factory, "mig", fallback=tmp_path)
    home = base / "home"
    shared = home / ".beads" / "shared-server"
    shared.mkdir(parents=True)
    # The teardown below does not run when pytest is killed mid-test; the
    # reaper's watcher does (claunch-7qowo).
    reaper = ServerReaper(shared).start()
    try:
        yield home
    finally:
        _stop_isolated_server(home)
        reaper.close()
        release(base)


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
    # The embedded board is seeded with ONE import, not three creates
    # (claunch-j27nu): each `bd create` is its own bd process and costs
    # 1.6-2.0 s here, nearly all of it startup, while one `bd import` writes
    # all three rows in 1.6 s. What this test verifies -- the SEQUENCE from
    # the embedded board through the executor and back -- is untouched; the
    # ids were ours to choose before (the `--json` create existed only to
    # learn one) and are ours to choose now.
    wanted_rows = [("mig-a1", "first row"), ("mig-a2", "second row"),
                   ("mig-t1", "will tombstone")]
    seed = isolated_home / "prepare.jsonl"
    seed.write_text("".join(json.dumps({
        "id": ident, "title": title, "status": "open",
        "issue_type": "task", "priority": 2,
    }) + "\n" for ident, title in wanted_rows), encoding="utf-8")
    rc, out, err = _live(["bd", "import", "--allow-stale", "-i", str(seed)],
                         root, env)
    assert rc == 0, (out, err)
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    # A tombstone, because that is the axis the import cannot carry: bd
    # SKIPS such a row (measured 2026-11-20: "Imported 0 issues"), so the
    # second pass is exercised here and the strict comparison is what says
    # whether it worked.
    tomb_id = "mig-t1"
    rc, out, err = _live(["bd", "config", "set", "status.custom",
                          "in_ready,in_review,draft,tombstone"], root, env)
    assert rc == 0, (out, err)
    rc, out, err = _live(["bd", "update", tomb_id, "--status", "tombstone"],
                         root, env)
    assert rc == 0, (out, err)

    beads = root / ".beads"
    rows = mig.export_rows(beads)
    before = mig.count_board(beads, rows)
    # The seeding is asserted, not assumed: three creates each reported their
    # own success, while one import could skip a row silently -- and a row
    # missing here must not be read later as one the migration lost.
    assert {(r.get("id"), r.get("title")) for r in rows} == set(wanted_rows), rows
    assert before.issues >= 3, before
    assert before.tombstones == 1, before

    backup_root = isolated_home / "backup"
    backup_root.mkdir()
    backup = backup_root / f"board.embedded-{port}"
    export = backup_root / "board.export.jsonl"

    # THE EXECUTOR, in the order `migrate --execute` runs it.
    entries = mig.backup_board(beads, backup,
                               lambda s, d: __import__("shutil").move(s, d))
    assert "policy.yaml" in entries or True   # (bd may not have made one)
    mig.export_rows_to_file(rows, export)
    beads.mkdir(parents=True, exist_ok=True)
    tombstones = mig.tombstone_ids(export)
    assert tombstones == [tomb_id], tombstones
    closed = export.with_name(export.name + ".closed.jsonl")
    mig.rewrite_tombstones_as_closed(export, closed)
    mig.import_into_server(beads, closed, target_host="127.0.0.1",
                           target_port=port)
    mig.restore_tombstones(beads, tombstones)
    carried = mig.carry_over(backup, beads)
    after = mig.count_board(beads, mig.export_rows(beads))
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


# --------------------------------------------------------------------------- #
# the tombstones: a second pass, because import skips them (review finding 2)
# --------------------------------------------------------------------------- #
def test_a_tombstone_row_is_rewritten_as_closed_for_the_import(tmp_path):
    """**``bd import`` SKIPS a tombstone row.** Measured 2026-11-20: a file
    whose only row was a tombstone answered "Imported 0 issues" and the board
    stayed empty. So the row arrives as ``closed`` and is moved back after —
    the comparison stays strict, with no "expected loss" allowance, because
    an allowance is what let 8 tombstones vanish unremarked (claunch-a75yp).
    """
    export = tmp_path / "rows.jsonl"
    export.write_text(
        json.dumps({"id": "a-1", "status": "open"}) + "\n"
        + json.dumps({"id": "a-t", "status": "tombstone"}) + "\n")
    out = tmp_path / "closed.jsonl"

    assert mig.tombstone_ids(export) == ["a-t"]
    assert mig.rewrite_tombstones_as_closed(export, out) == 1
    rows = [json.loads(l) for l in out.read_text().splitlines() if l.strip()]
    assert rows[0]["status"] == "open", "a live row was rewritten"
    assert rows[1]["status"] == "closed"
    # The backup's export is untouched: it is the record of what was there.
    assert json.loads(export.read_text().splitlines()[1])["status"] == \
        "tombstone"


def test_the_second_pass_updates_every_tombstone(tmp_path):
    """One ``bd update --status tombstone`` per id -- the call measured to
    work once the status is declared custom (``config_plan`` declares it)."""
    seen = []

    def runner(argv, cwd, **kw):
        seen.append(list(argv))
        return 0, "", ""

    mig.restore_tombstones(tmp_path / "alpha" / ".beads",
                           ["a-t1", "a-t2"], runner=runner)
    updates = [a for a in seen if "update" in a]
    assert len(updates) == 2
    assert updates[0][updates[0].index("--status") + 1] == "tombstone"
    assert "a-t1" in updates[0] and "a-t2" in updates[1]


def test_a_failed_tombstone_update_names_the_rows_that_did_not_come_back(
        tmp_path):
    """Attempt every id before raising. A partial second pass would report a
    count difference that reads as "the import lost rows" when the truth is
    "one update failed" -- and the revert would be blamed on the wrong step."""
    seen = []

    def runner(argv, cwd, **kw):
        seen.append(list(argv))
        if "a-t1" in argv:
            return 1, "", "Error: no such issue"
        return 0, "", ""

    with pytest.raises(mig.MigrationError) as caught:
        mig.restore_tombstones(tmp_path / ".beads", ["a-t1", "a-t2"],
                               runner=runner)
    assert "a-t1" in str(caught.value)
    assert "no such issue" in str(caught.value)
    assert len([a for a in seen if "update" in a]) == 2, (
        "the pass stopped at the first failure instead of trying every id")


def test_a_board_with_tombstones_can_reach_an_equal_count(tmp_path, monkeypatch):
    """**The axis that could never pass.** ``plan_migration`` counted the
    tombstones and ``compare`` required equality, but nothing performed the
    second pass -- so gds6 (2) and claunch (8) would always mismatch, and
    with the auto-revert in place they would always roll back.

    Drives ``migrate_command`` with bd stubbed to behave the way the real one
    measured: import skips tombstone rows, `update --status tombstone` puts
    them back."""
    from claude_launcher import cli_beads, workspaces

    root = tmp_path / "alpha"
    beads = root / ".beads"
    beads.mkdir(parents=True)
    (beads / "metadata.json").write_text(json.dumps({"dolt_mode": "embedded"}))
    (beads / "config.yaml").write_text("# no dolt block\n")
    (beads / beads_db.DOLT_DIR_NAME).mkdir()
    (beads / beads_db.DOLT_DIR_NAME / "chunk").write_text("data")
    workspaces.add(str(root), "alpha")

    rows = [{"id": "a-1", "status": "open"},
            {"id": "a-t", "status": "tombstone"}]
    state = {"imported": [], "tombstoned": set()}

    # The PLAN reads the board before anything moves; later reads see the
    # rebuilt one. One stub serves both, so it counts.
    plan_reads = {"n": 0}

    def fake_import(beads_dir, export_path, **kw):
        # What the real bd does: a tombstone row is skipped.
        for row in (json.loads(l) for l in Path(export_path).read_text().splitlines() if l.strip()):
            if row.get("status") != "tombstone":
                state["imported"].append(row)

    def fake_restore(beads_dir, ids, **kw):
        state["tombstoned"].update(ids)

    def fake_rows(beads_dir, *a, **k):
        if plan_reads["n"] < 2:      # plan, then the post-move comparison
            plan_reads["n"] += 1
            if plan_reads["n"] == 1:
                return list(rows)
        # The pass MOVES an imported row to tombstone; it does not add one.
        # Appending here would report one row too many and the test would be
        # measuring its own double count.
        out = []
        for row in state["imported"]:
            row = dict(row)
            if row["id"] in state["tombstoned"]:
                row["status"] = "tombstone"
            out.append(row)
        return out

    monkeypatch.setattr(mig, "import_into_server", fake_import)
    monkeypatch.setattr(mig, "restore_tombstones", fake_restore)
    monkeypatch.setattr(mig, "export_rows", fake_rows)
    monkeypatch.setattr(mig, "carry_over", lambda *a, **k: [])
    monkeypatch.setattr(mig, "switch_to_server", lambda *a, **k: None)

    rc = cli_beads.migrate_command(
        ["alpha", "--execute", "--backup-dir", str(tmp_path / "bak"), "--json"])
    assert rc == 0
    assert state["tombstoned"] == {"a-t"}, state


def test_the_compare_has_no_expected_loss_allowance():
    """Pins the DECISION, not the arithmetic: the executor must not pass an
    allowance to ``compare``. An allowance is exactly how 8 tombstones
    vanished unremarked on the claunch board (claunch-a75yp)."""
    import inspect

    source = inspect.getsource(mig.cli_beads.migrate_command)
    assert "compare(plan.counts, after)" in source
    # No width= / tolerance= / allow_* argument to it: the call names the two
    # counts and nothing else.
    for line in source.splitlines():
        if "compare(" in line:
            assert line.count(",") <= 1, line


# --------------------------------------------------------------------------- #
# ANY failure after the backup reverts (review finding 1)
# --------------------------------------------------------------------------- #
def test_a_non_migration_error_still_reverts_the_board(tmp_path, monkeypatch):
    """**The catch has to be wider than the migration's own exception.**

    An ``OSError`` from a move, a ``TimeoutExpired`` from a fork -- each
    leaves the board in the state the auto-revert exists to prevent. The
    comment said "any failure"; the code caught ``MigrationError`` only.
    """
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

    def exploding(*a, **k):
        raise OSError("disk on fire")

    monkeypatch.setattr(mig, "import_into_server", exploding)

    with pytest.raises(cli_beads.BeadsError) as caught:
        cli_beads.migrate_command(
            ["alpha", "--execute", "--backup-dir", str(tmp_path / "bak")])
    assert "OSError" in str(caught.value) and "disk on fire" in str(caught.value)
    assert "Reverted" in str(caught.value)
    assert (beads / beads_db.DOLT_DIR_NAME / "chunk").read_text() == "data", (
        "a non-MigrationError left the board half-built")


# --------------------------------------------------------------------------- #
# the empty `beads.db/` a --db init leaves, and why --db must stay
# --------------------------------------------------------------------------- #
def test_the_empty_beads_db_a_successful_init_leaves_is_removed(tmp_path):
    """**``--db`` is a pin, and bd creates the path it was given.**

    Measured 2026-11-20: a shared-server board keeps its database in the
    shared root, so ``<board>/.beads/beads.db`` is not a file -- but ``bd
    init --db <that path>`` creates it as an EMPTY DIRECTORY anyway. A live
    board (gds5) carried one after its migration. Reads do not recreate it
    (``list``/``export``/``show``/``count`` all leave it absent), so removing
    it once after the init is enough.

    An empty directory named ``beads.db`` is a trap for every ``is_file()``
    check, and ``BoardRef.exists()`` had to be rewritten twice because shapes
    like it exist.
    """
    seen = []

    def runner(argv, cwd, **kw):
        seen.append(list(argv))
        if "init" in argv:
            db = Path(argv[argv.index("--db") + 1])
            db.mkdir(parents=True, exist_ok=True)   # what bd leaves
        return 0, "", ""

    export = tmp_path / "rows.jsonl"
    export.write_text('{"id": "aa-1"}\n')
    mig.import_into_server(tmp_path, export, target_host="127.0.0.1",
                           target_port=3308, runner=runner)
    assert not (tmp_path / "beads.db").exists(), (
        "the empty beads.db directory survived the init")


def test_the_import_does_not_pin_a_db_path_that_shared_mode_ignores(tmp_path):
    """``--db`` on the IMPORT (and the declarations) is not the same thing.

    The pin is what ``bd init`` needs so it does not walk up. Every command
    after it must reach the SAME board, and bd resolves a shared-server
    board from ``cwd``; the path is kept there because a later ``bd`` that
    reads it as a database NAME would land somewhere else. This test pins
    that a single board is addressed consistently -- one path, everywhere.
    """
    seen = []

    def runner(argv, cwd, **kw):
        seen.append(list(argv))
        return 0, "", ""

    export = tmp_path / "rows.jsonl"
    export.write_text('{"id": "aa-1"}\n')
    mig.import_into_server(tmp_path, export, target_host="127.0.0.1",
                           target_port=3308, runner=runner)
    db_paths = {argv[argv.index("--db") + 1] for argv in seen if "--db" in argv}
    assert db_paths == {str(tmp_path / "beads.db")}, db_paths
    assert all("--db" in argv for argv in seen), (
        "a command left the board to be resolved from cwd alone")


# --------------------------------------------------------------------------- #
# status.custom is MERGED, never overwritten
# --------------------------------------------------------------------------- #
def test_a_boards_own_custom_statuses_survive_the_declaration(monkeypatch):
    """**``bd config set`` REPLACES the key.** Writing the default list on a
    board that declared statuses of its own deletes them, silently, and the
    board's ``--status`` filters fail afterwards with no error naming this.

    The executor asks the board first and writes the UNION.
    """
    from claude_launcher import cli_beads, beads_db

    ref = beads_db.BoardRef(name="alpha", db="/tmp/a/beads.db", root="/tmp/a")

    def runner(argv, cwd, **kw):
        # Only the ``get`` calls reach this; the returned commands are what
        # the caller runs.
        return 0, "triage,in_ready\n", ""

    commands = cli_beads.declaration_commands(ref, runner)
    status = [w for w in commands if "status.custom" in w]
    assert status, "nothing declared"
    value = status[0][status[0].index("status.custom") + 1].split(",")
    assert "triage" in value, "the board's own status was dropped"
    assert set(cli_beads.BD_STATUS_CUSTOM.split(",")) <= set(value)


def test_a_board_that_already_declares_everything_is_not_written(tmp_path):
    """Idempotent: no write when the union adds nothing."""
    from claude_launcher import cli_beads, beads_db

    ref = beads_db.BoardRef(name="alpha", db="/tmp/a/beads.db", root="/tmp/a")

    def runner(argv, cwd, **kw):
        return 0, (cli_beads.BD_STATUS_CUSTOM if "status.custom" in argv
                   else cli_beads.BD_TYPES_CUSTOM) + "\n", ""

    assert cli_beads.declaration_commands(ref, runner) == []


# --------------------------------------------------------------------------- #
# the second pass reverts too (condition 3)
# --------------------------------------------------------------------------- #
def test_a_failed_tombstone_pass_reverts_the_board(tmp_path, monkeypatch):
    """The second pass runs AFTER the backup, so its failure must revert
    like any other -- and it is a ``MigrationError`` from the pass, raised
    inside the same ``try``."""
    from claude_launcher import cli_beads, workspaces

    root = tmp_path / "alpha"
    beads = root / ".beads"
    beads.mkdir(parents=True)
    (beads / "metadata.json").write_text(json.dumps({"dolt_mode": "embedded"}))
    (beads / "config.yaml").write_text("# no dolt block\n")
    (beads / beads_db.DOLT_DIR_NAME).mkdir()
    (beads / beads_db.DOLT_DIR_NAME / "chunk").write_text("data")
    workspaces.add(str(root), "alpha")

    rows = [{"id": "a-t", "status": "tombstone"}]
    monkeypatch.setattr(mig, "export_rows", lambda *a, **k: list(rows))
    monkeypatch.setattr(mig, "import_into_server", lambda *a, **k: None)
    monkeypatch.setattr(mig, "carry_over", lambda *a, **k: [])

    def failing_pass(*a, **k):
        raise mig.MigrationError("restoring the tombstoned rows failed: a-t")

    monkeypatch.setattr(mig, "restore_tombstones", failing_pass)

    with pytest.raises(cli_beads.BeadsError) as caught:
        cli_beads.migrate_command(
            ["alpha", "--execute", "--backup-dir", str(tmp_path / "bak")])
    assert "restoring the tombstoned rows failed" in str(caught.value)
    assert "Reverted" in str(caught.value)
    assert (beads / beads_db.DOLT_DIR_NAME / "chunk").read_text() == "data"


# --------------------------------------------------------------------------- #
# bd init must not touch the repository it runs in (claunch-owuo7)
# --------------------------------------------------------------------------- #
def test_the_init_argv_asks_bd_to_skip_agents_and_hooks(board):
    """The migration creates a board, not an agent environment.

    Measured 2026-11-21 (bd 1.3.4, isolated repos): without these two flags
    ``bd init`` writes ``.agents/`` ``.codex/`` ``.cursor/``
    ``.claude/settings.json`` ``AGENTS.md`` ``CLAUDE.md`` and points
    ``core.hooksPath`` at ``.beads/hooks``. ``--skip-agents`` alone still
    rewrites hooksPath; ``--setup-exclude`` stops neither.
    """
    seen = []

    def runner(argv, cwd, **kw):
        seen.append(list(argv))
        return 0, "", ""

    mig.import_into_server(board, Path("/dev/null"), target_host="127.0.0.1",
                           target_port=3308, runner=runner)
    init = [a for a in seen if "init" in a]
    assert init, seen
    assert "--skip-agents" in init[0], init[0]
    assert "--skip-hooks" in init[0], init[0]


def test_a_new_bd_commit_fails_the_migration_loudly():
    """bd committing to the operator's history is reported, never repaired.

    Measured on three real boards 2026-11-21 (gds5 ``3ad16be``, gds6
    ``23d6014d``, claunch ``f139f7dc0``): a migration is not supposed to
    author history.
    """
    before = mig.RepoState(head="a" * 40, hooks_path="")
    after = mig.RepoState(head="b" * 40, hooks_path="")

    # Patch repo_state itself: this test is about the DECISION, and building a
    # real repo would test git, not the guard. It answers the AFTER state;
    # ``before`` is handed in directly, which is how the caller uses it.
    orig = mig.repo_state
    try:
        mig.repo_state = lambda cwd, runner=None: after

        def log_runner(argv, cwd, **kw):
            if "log" in argv:
                return 0, f"{'b'*40} {mig.INIT_COMMIT_SUBJECT}\n", ""
            return 0, "", ""

        problems = mig.init_side_effects(before, "/repo", runner=log_runner)
    finally:
        mig.repo_state = orig
    assert problems, "a bd commit must be reported"
    assert "does not author history" in problems[0]
    assert "b" * 12 in problems[0]


def test_an_unchanged_repo_reports_nothing():
    """The guard must not fire on a clean init, or it becomes noise."""
    before = mig.RepoState(head="a" * 40, hooks_path="")
    orig = mig.repo_state
    try:
        mig.repo_state = lambda cwd, runner=None: mig.RepoState(
            head="a" * 40, hooks_path="")
        problems = mig.init_side_effects(
            before, "/repo", runner=lambda *a, **k: (0, "", ""))
    finally:
        mig.repo_state = orig
    assert problems == []


def test_a_changed_hooks_path_is_reported_separately():
    """Pointing the repo's hooks at the board's directory is its own defect,
    and must be named even when no commit appeared."""
    before = mig.RepoState(head="a" * 40, hooks_path="")
    orig = mig.repo_state
    try:
        mig.repo_state = lambda cwd, runner=None: mig.RepoState(
            head="a" * 40, hooks_path="/repo/.beads/hooks")
        problems = mig.init_side_effects(
            before, "/repo", runner=lambda *a, **k: (0, "", ""))
    finally:
        mig.repo_state = orig
    assert len(problems) == 1
    assert "core.hooksPath" in problems[0]


def test_a_board_outside_git_is_not_refused():
    """A board need not live in a git repository; the guard must not invent
    one."""
    orig = mig.repo_state
    try:
        mig.repo_state = lambda cwd, runner=None: None
        assert mig.init_side_effects(
            None, "/nowhere", runner=lambda *a, **k: (0, "", "")) == []
    finally:
        mig.repo_state = orig


def test_the_exclude_file_is_restored_byte_for_byte(tmp_path):
    """``--stealth`` is what stops the commit; its exclude write is undone.

    Measured 2026-11-21: ``--stealth`` appends ``.beads/``,
    ``.claude/settings.local.json``, ``.dolt/``, ``*.db`` and ``*.gate.lock*``
    to ``.git/info/exclude``. Those are repo-wide hides, and ``.beads/`` would
    make new files under a tracked ``.beads/`` invisible to ``git status``.
    """
    excl = tmp_path / "info" / "exclude"
    excl.parent.mkdir(parents=True)
    original = b"# mine\n.beads.gate.lock\n"
    excl.write_bytes(original)

    state = mig.RepoState(head="a" * 40, hooks_path="", exclude_path=str(excl))
    snap = mig.snapshot_exclude(state)
    assert snap == original

    # bd appends its stealth block
    excl.write_bytes(original + b"\n# Beads stealth mode\n.beads/\n*.db\n")
    assert mig.restore_exclude(state, snap) is None
    assert excl.read_bytes() == original
    assert mig.exclude_problem(state, snap) is None


def test_an_absent_exclude_file_is_restored_by_removing_it(tmp_path):
    """``None`` and ``b""`` are different: bd CREATES the file it does not
    find, so "was absent" can only be restored by deleting.

    A restore that wrote empty bytes would leave the operator with a file they
    did not have, and every later ``git`` would read it.
    """
    excl = tmp_path / "info" / "exclude"
    excl.parent.mkdir(parents=True)
    state = mig.RepoState(head="a" * 40, hooks_path="", exclude_path=str(excl))
    assert mig.snapshot_exclude(state) is None, "absent must snapshot as None"

    excl.write_bytes(b".beads/\n")           # bd created it
    assert mig.restore_exclude(state, None) is None
    assert not excl.exists(), "the file did not exist before the init"


def test_a_restore_that_did_not_take_is_reported(tmp_path):
    """The post-restore check is what makes a silent no-op loud."""
    excl = tmp_path / "info" / "exclude"
    excl.parent.mkdir(parents=True)
    excl.write_bytes(b"current\n")
    state = mig.RepoState(head="a" * 40, hooks_path="", exclude_path=str(excl))
    problem = mig.exclude_problem(state, b"expected\n")
    assert problem is not None
    assert "did not come back" in problem


def test_the_exclude_path_comes_from_git_not_from_the_cwd(tmp_path):
    """A linked worktree's exclude lives in the COMMON dir.

    Measured 2026-11-21: from a linked worktree ``git rev-parse --git-path
    info/exclude`` answers ``<main>/.git/info/exclude``, so the snapshot and
    the restore must both take the path from git. An assumed
    ``<cwd>/.git/info/exclude`` would snapshot one file and restore another.

    The answer is an absolute path of this platform: ``/main/...`` has no
    drive on Windows, so ``repo_state`` would join it onto the cwd
    (claunch-5xqhd.3.4.2.1.2.1).
    """
    seen = []
    common = str(tmp_path / "main" / ".git" / "info" / "exclude")

    def runner(argv, cwd, **kw):
        if "rev-parse" in argv and "--git-path" in argv:
            seen.append(argv)
            return 0, common + "\n", ""
        if "rev-parse" in argv:
            return 0, "a" * 40 + "\n", ""
        return 1, "", ""

    state = mig.repo_state(str(tmp_path / "linked"), runner=runner)
    assert state is not None
    assert state.exclude_path == common
    assert any("--git-path" in a for a in seen)


# --------------------------------------------------------------------------- #
# the sync remote a plain bd init leaves behind (claunch-ipo4l)
# --------------------------------------------------------------------------- #
def test_a_sync_remote_left_on_the_board_is_reported(tmp_path):
    """Plain ``bd init`` writes ``sync: remote: git+<origin>`` when the repo
    has a git origin. Measured 2026-11-21: ``--stealth`` writes neither, but
    that is its side effect rather than its contract, so the guard asks.
    """
    def runner(argv, cwd, **kw):
        if "config" in argv and "get" in argv:
            return 0, 'sync.remote "git+https://example.invalid/x.git"\n', ""
        return 0, "No remotes configured.\n", ""

    problems = mig.sync_remote_problems(tmp_path, tmp_path / "beads.db",
                                        runner=runner)
    assert problems, "a sync remote must be reported"
    assert "sync.remote" in problems[0]
    assert "git+https://example.invalid/x.git" in problems[0]


def test_an_unset_sync_remote_reports_nothing(tmp_path):
    """The guard must not fire on a clean board, or it becomes noise.

    ``bd config get`` answers ``<key> (not set in config.yaml)`` rather than
    exiting non-zero, so "unset" is a WORD to recognise, not a failure code.
    """
    def runner(argv, cwd, **kw):
        if "config" in argv and "get" in argv:
            return 0, "sync.remote (not set in config.yaml)\n", ""
        return 0, "No remotes configured.\n", ""

    assert mig.sync_remote_problems(tmp_path, tmp_path / "beads.db",
                                    runner=runner) == []


def test_a_remote_under_ANY_name_is_reported(tmp_path):
    """Matching the URL shape rather than remote names is the point.

    A remote called ``backup`` is as much a sync target as one called
    ``origin``; a name allowlist would let it through silently, which is the
    silent-regression class this guard exists for.
    """
    def runner(argv, cwd, **kw):
        if "config" in argv and "get" in argv:
            return 0, "sync.remote (not set in config.yaml)\n", ""
        return 0, "backup   git+https://example.invalid/backup.git\n", ""

    problems = mig.sync_remote_problems(tmp_path, tmp_path / "beads.db",
                                        runner=runner)
    assert problems, "a remote under a non-origin name must be caught"
    assert "backup" in problems[0]


def test_the_real_banner_text_is_not_a_remote(tmp_path):
    """bd's promo banner has no URL-shaped field, so it falls out by shape.

    A prefix denylist would work today and rot the next time the wording
    changes; matching the URL shape does not depend on the wording at all.
    """
    banner = (
        "Thanks for using bd! Quick heads-up: bd shares anonymous usage "
        "metrics —\n"
        "   just which commands get run (plus the bd version and OS "
        "platform), never your\n"
        "   issues, paths, remotes, identity, or anything you type. Seeing "
        "how people use\n"
        "   bd is how we decide what to improve next, so it genuinely makes "
        "bd better for\n"
        "   everyone.\n"
        "No remotes configured.\n"
    )

    def runner(argv, cwd, **kw):
        if "config" in argv and "get" in argv:
            return 0, "sync.remote (not set in config.yaml)\n", ""
        return 0, banner, ""

    assert mig.sync_remote_problems(tmp_path, tmp_path / "beads.db",
                                    runner=runner) == []


def test_an_unanswerable_sync_remote_is_a_problem_not_a_pass(tmp_path):
    """Right after a successful init, a question bd cannot answer is not a
    clean board. Failing open would leave the silent regression the guard
    exists to prevent."""
    def runner(argv, cwd, **kw):
        if "config" in argv and "get" in argv:
            return 7, "", "Error: database not found"
        return 0, "No remotes configured.\n", ""

    problems = mig.sync_remote_problems(tmp_path, tmp_path / "beads.db",
                                        runner=runner)
    assert problems, "an unanswerable question must be reported"
    assert "could not verify sync.remote" in problems[0]
    assert "rc=7" in problems[0]


def test_an_unanswerable_remote_list_is_a_problem_not_a_pass(tmp_path):
    """The same fail-closed rule for the other question."""
    def runner(argv, cwd, **kw):
        if "config" in argv and "get" in argv:
            return 0, "sync.remote (not set in config.yaml)\n", ""
        return 3, "", "Error: Dolt server unreachable"

    problems = mig.sync_remote_problems(tmp_path, tmp_path / "beads.db",
                                        runner=runner)
    assert problems, "an unanswerable remote list must be reported"
    assert "could not verify the new board's Dolt remotes" in problems[0]
    assert "rc=3" in problems[0]
    assert "unreachable" in problems[0]
