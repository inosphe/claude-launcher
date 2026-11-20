"""Move an embedded bd board onto a Dolt server, or say what that would cost.

**The axis.** ``claunch-e0sop`` is br(SQLite) -> bd(Dolt). This is the next
one: a bd board's ``embeddeddolt`` -> a Dolt *server*. They share no step.

**Why a plan and an executor rather than one command.** Every migration of
this kind is judged by its losses, and the losses here are counted before
anything moves: ``bd export`` writes issue rows and their comments, and
``bd dep list`` is a SEPARATE read that the export does not carry. A mover
that exported, imported, and compared "issue count" would report success
while dropping every edge and every tombstone (claunch-a75yp measured 8
tombstones and 4 edges lost this way on the ``claunch`` board).

**What is deliberately NOT here.** ``cp -a`` (Dolt is corrupt by it -- the
measured answer is ``mv`` on a stopped board), and ``bd init
--shared-server`` (it pins port 3308 machine-wide and rewrites any config
that says otherwise; measured 2026-11-20). A caller supplying ``--server``
flags to a throwaway port is how this module is exercised.

**The two files a board's mode lives in.** ``config.yaml``'s
``dolt.shared-server`` is what ``bd`` obeys; ``metadata.json``'s
``dolt_mode`` is what claunch reads. Neither updates the other, so the
switch step writes BOTH, and the revert is a file edit -- ``bd config set
dolt.shared-server false`` returns 0 and writes nothing when the board's
server is unreachable (measured), which is exactly when a revert is needed.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import beads_db, beads_service, cli_beads

#: ``bd`` writes a tombstone as a row with this status; ``bd import`` silently
#: SKIPS those rows (its own help says so, and claunch-a75yp measured 8 lost
#: on the ``claunch`` board). They are counted separately so a comparison
#: cannot pass on row count alone.
TOMBSTONE = "tombstone"


class MigrationError(Exception):
    """The migration cannot be planned or must stop."""


@dataclass
class BoardCounts:
    """What one board holds, on each of the four axes that get lost.

    Four because they are lost independently: ``bd export`` carries rows and
    comments but no edges, ``bd import`` drops tombstones, and an edge whose
    parent is closed is refused outright by some engines. A table with one
    "count" column cannot show which of them went missing.
    """

    issues: int = 0
    comments: int = 0
    edges: int = 0
    tombstones: int = 0

    def as_dict(self) -> dict:
        return {"issues": self.issues, "comments": self.comments,
                "edges": self.edges, "tombstones": self.tombstones}

    def diff(self, other: "BoardCounts") -> Dict[str, int]:
        """``self`` minus ``other`` per axis. Zero everywhere is the goal."""
        return {k: getattr(self, k) - getattr(other, k)
                for k in ("issues", "comments", "edges", "tombstones")}

    def total(self) -> int:
        return self.issues + self.comments + self.edges + self.tombstones


@dataclass
class MigrationPlan:
    """What a dry run reports: the counts, the paths, and the losses."""

    board: str
    root: str
    beads_dir: str
    mode: str
    counts: BoardCounts
    target_host: str
    target_port: int
    backup_dir: str
    export_path: str
    #: Losses this procedure is KNOWN to produce, named per axis rather than
    #: promised away. Empty means "nothing measured to be lost on this
    #: board", not "nothing can be lost".
    expected_losses: List[str] = field(default_factory=list)
    #: The commands a rollback would run, so the operator sees them BEFORE
    #: approving rather than after something goes wrong.
    rollback: List[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "board": self.board,
            "root": self.root,
            "beads_dir": self.beads_dir,
            "mode": self.mode,
            "counts": self.counts.as_dict(),
            "target": f"{self.target_host}:{self.target_port}",
            "backup_dir": self.backup_dir,
            "export_path": self.export_path,
            "expected_losses": list(self.expected_losses),
            "rollback": list(self.rollback),
        }


def count_board(beads_dir: Path, export_rows: Sequence[dict],
                dep_reader: Callable[[Sequence[str]], List[dict]]) -> BoardCounts:
    """Count one board on all four axes.

    ``export_rows`` is ``bd export --all`` parsed: it answers issues,
    comments and tombstones. ``dep_reader`` takes issue ids and answers
    dependency records -- a DIFFERENT command, because the export does not
    carry edges. Injected so a test never forks ``bd``.
    """
    tombstones = sum(1 for r in export_rows
                     if (r.get("status") or "").lower() == TOMBSTONE)
    comments = sum(len(r.get("comments") or []) for r in export_rows)
    ids = [r["id"] for r in export_rows
           if isinstance(r.get("id"), str) and r["id"]
           and (r.get("status") or "").lower() != TOMBSTONE]
    edges = len(dep_reader(ids)) if ids else 0
    return BoardCounts(issues=len(export_rows), comments=comments,
                       edges=edges, tombstones=tombstones)


def plan_migration(
    ref: beads_db.BoardRef, *, target_host: str, target_port: int,
    backup_root: Path, export_rows: Sequence[dict],
    dep_reader: Callable[[Sequence[str]], List[dict]],
) -> MigrationPlan:
    """The dry run: what would move, where it would go, what it would cost.

    Refuses a board that is not embedded. Migrating a board that already
    reads through a server is not a no-op to be idempotent about -- it is
    either already done (nothing to do, say so) or in the mismatch state
    (fix the disagreement first, ``claunch-d4z32``). Running the mover over
    it would write the yaml twice and re-export a live board.
    """
    beads_dir = Path(ref.root) / cli_beads.BEADS_DIR
    mode = beads_service.board_board_mode(beads_dir)
    if mode == beads_service.BOARD_SERVER:
        raise MigrationError(
            f"board {ref.name} already reads through a Dolt server; there is "
            f"nothing to migrate")
    if mode == beads_service.BOARD_MODE_MISMATCH:
        raise MigrationError(
            f"board {ref.name} is in a mixed state -- metadata.json and "
            f"config.yaml disagree about its storage mode. Settle which is "
            f"true before migrating: a mover would write both files and make "
            f"the disagreement invisible")
    counts = count_board(beads_dir, export_rows, dep_reader)
    losses = []
    if counts.tombstones:
        losses.append(
            f"{counts.tombstones} tombstone row(s): bd import skips them "
            f"(claunch-a75yp); a second pass must re-import them as closed "
            f"and then move each one back with 'bd update <id> --status "
            f"tombstone'")
    backup = Path(backup_root) / f"{ref.name}.embedded-{target_port}"
    export = Path(backup_root) / f"{ref.name}.export.jsonl"
    return MigrationPlan(
        board=ref.name, root=str(ref.root), beads_dir=str(beads_dir),
        mode=mode, counts=counts, target_host=target_host,
        target_port=target_port, backup_dir=str(backup),
        export_path=str(export), expected_losses=losses,
        rollback=[
            f"stop bd against this board, then restore {backup} over "
            f"{beads_dir} (mv, not cp -- Dolt is corrupt by copy)",
            f"remove the dolt: block from {beads_dir / 'config.yaml'} -- "
            f"'bd config set dolt.shared-server false' returns 0 and writes "
            f"nothing when the server is unreachable (measured)",
            f"restore dolt_mode in {beads_dir / 'metadata.json'} to "
            f"'embedded'",
        ],
    )


def _run(argv: List[str], cwd: str, timeout: float = 300.0
         ) -> Tuple[int, str, str]:
    """Fork ``bd`` and answer ``(code, stdout, stderr)``.

    ``errors="replace"`` and explicit utf-8 for the reason
    ``cli_beads._subprocess_runner`` gives: a Korean title read with the
    locale codec kills the reader thread and the caller judges a partial
    stdout.
    """
    proc = subprocess.run(
        argv, cwd=cwd, check=False, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr


def default_dep_reader(beads_dir: Path, runner: Callable = _run,
                       chunk: int = 40) -> Callable[[Sequence[str]], List[dict]]:
    """A ``dep_reader`` that asks ``bd`` in chunks.

    Chunked because ``bd dep list`` is one board invocation and this board
    takes 2.5s each (measured 2026-11-20 on the ``claunch`` board, 3489
    issues). A single call naming every id did not finish inside 100s. The
    chunk size is a guess at a safe argv length, not a measured optimum.
    """
    db = Path(beads_dir) / "beads.db"

    def read(ids: Sequence[str]) -> List[dict]:
        out: List[dict] = []
        ids = list(ids)
        for start in range(0, len(ids), chunk):
            batch = ids[start:start + chunk]
            code, stdout, stderr = runner(
                [cli_beads.BINARY, "--db", str(db), "dep", "list", *batch,
                 "--json"],
                str(Path(beads_dir).parent))
            if code != 0:
                raise MigrationError(
                    f"reading dependencies failed ({code}): "
                    f"{(stderr or stdout or '').strip()[:300]}")
            try:
                rows = json.loads(stdout)
            except ValueError as exc:
                raise MigrationError(
                    f"reading dependencies answered unparseable JSON: {exc}"
                ) from exc
            out.extend(rows if isinstance(rows, list) else [])
        return out

    return read


def export_rows(beads_dir: Path, runner: Callable = _run) -> List[dict]:
    """``bd export --all`` parsed into rows.

    ``--all`` rather than the default: the default EXCLUDES infrastructure
    beads and memories, and a migration that silently drops them is the
    failure this whole module exists to prevent.
    """
    db = Path(beads_dir) / "beads.db"
    code, stdout, stderr = runner(
        [cli_beads.BINARY, "--db", str(db), "export", "--all"],
        str(Path(beads_dir).parent))
    if code != 0:
        raise MigrationError(
            f"exporting the board failed ({code}): "
            f"{(stderr or stdout or '').strip()[:300]}")
    rows = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError as exc:
            raise MigrationError(
                f"the export carried an unparseable line: {exc}") from exc
    return rows


def backup_board(beads_dir: Path, backup_dir: Path, mover: Callable[[str, str], None]
                 ) -> None:
    """Move the board's Dolt directory aside, whole.

    ``mv`` and not ``cp``: a copied Dolt directory is corrupt (measured --
    the noms chunk store and the manifest do not survive a copy), and a
    backup you cannot restore from is worse than none. ``mover`` is injected
    so a test never moves a real board.

    The board must be STOPPED first. Nothing here enforces that -- a live
    ``bd`` holds the Dolt lock, and the operator is the one who knows
    whether a session is reading it.
    """
    backup_dir = Path(backup_dir)
    backup_dir.parent.mkdir(parents=True, exist_ok=True)
    if backup_dir.exists():
        raise MigrationError(
            f"refusing to overwrite an existing backup at {backup_dir}; "
            f"move it aside or name another target")
    source = Path(beads_dir) / beads_db.DOLT_DIR_NAME
    if not source.is_dir():
        raise MigrationError(
            f"{source} is not there -- this board has no embedded Dolt "
            f"directory to move")
    mover(str(source), str(backup_dir))


def import_into_server(beads_dir: Path, export_path: Path, *,
                       target_host: str, target_port: int,
                       runner: Callable = _run) -> None:
    """Create the board on ``target`` and fill it from the export.

    ``bd init --server --server-host --server-port`` rather than
    ``--shared-server``: the latter pins port 3308 machine-wide and rewrites
    a config that names anything else (measured 2026-11-20 -- it replaced
    ``listener.port: 3391`` with 3308 and started a server there). The
    caller passes the machine's shared-server address when that is the
    production target; this function does not choose it.
    """
    db = Path(beads_dir) / "beads.db"
    root = str(Path(beads_dir).parent)
    init = [cli_beads.BINARY, "--db", str(db), "init",
            "--non-interactive", "--server",
            "--server-host", target_host, "--server-port", str(target_port),
            "--prefix", beads_db.prefix_for(Path(root).name)]
    code, stdout, stderr = runner(init, root)
    if code != 0:
        # bd init leaves a `beads.db` DIRECTORY behind even when it refuses,
        # and BoardRef.exists() counts that as a board. Measured 2026-11-20:
        # after a refused init the workspace answered "no beads database
        # found" while its real data sat in the backup -- a board that looks
        # present and cannot be read, which is the state a revert is supposed
        # to rescue the operator FROM. Removed here so the revert path is
        # reachable.
        _discard_failed_init(db)
        raise MigrationError(
            f"initialising the board on {target_host}:{target_port} failed "
            f"({code}): {(stderr or stdout or '').strip()[:400]}")
    # The declarations first: without them the import aborts at the first
    # custom-status row. Same sequence the rebuild path uses.
    for cmd in cli_beads.config_plan(
            beads_db.BoardRef(name=Path(root).name, db=str(db), root=root)):
        code, stdout, stderr = runner(cmd, root)
        if code != 0:
            raise MigrationError(
                f"declaring statuses on the new board failed "
                f"({code}): {(stderr or stdout or '').strip()[:400]}")
    code, stdout, stderr = runner(
        [cli_beads.BINARY, "--db", str(db), "import", "--allow-stale",
         "-i", str(export_path)], root)
    if code != 0:
        raise MigrationError(
            f"importing into the new board failed ({code}): "
            f"{(stderr or stdout or '').strip()[:400]}")


def _discard_failed_init(db: Path) -> None:
    """Remove the empty ``beads.db`` DIRECTORY a refused ``bd init`` leaves.

    **``rmdir``, not ``rmtree``.** ``rmdir`` is atomic with respect to the
    directory being empty -- the kernel refuses it if anything appeared
    between the check and the call -- so there is no window in which a file
    written by a concurrent ``bd`` is deleted along with the shell. A
    migration tool that deletes a boarded directory is a worse bug than the
    one this cleans up after, and "I checked it was empty a moment ago" is
    not the same guarantee.

    Any failure is swallowed: this runs on an error path, where losing the
    original refusal's message to a cleanup error would be strictly worse.
    """
    db = Path(db)
    if not db.is_dir():
        return
    try:
        db.rmdir()
    except OSError:
        return


def switch_to_server(beads_dir: Path, *, target_host: str, target_port: int,
                     shared_server: bool = True) -> None:
    """Point a board at a server. Delegates to the ONE writer.

    **``beads_service.write_board_mode`` owns both files** (claunch-d4z32
    item 1); this function exists only to name the intent at the call site
    the migration reads. It used to carry its own copy of the text surgery
    and wrote one file in one mode and the other in the other, which the
    AST test in ``tests/test_beads_shared_server_switch.py`` now forbids.

    **``shared_server=False`` is TEST-ONLY.** It writes no yaml key, which
    is the only way to point a board at a throwaway port: ``dolt.shared-server:
    true`` means "the machine's shared server", and ``bd`` then dials 3308
    whatever ``dolt_server_port`` says (measured 2026-11-20 -- a board whose
    metadata named 3391 answered ``Dolt server unreachable at
    127.0.0.1:3308`` the moment the key was written). It is deliberately
    unreachable from ``claunch beads migrate``, which has no address flag.

    The address arguments are honoured only in that test mode; production
    mode uses the machine's server and ignores them.
    """
    beads_dir = Path(beads_dir)
    if shared_server:
        beads_service.write_board_mode(beads_dir, shared_server=True)
        return
    # Test-only: no yaml key, and the address rides on the same writer so
    # there is still exactly one place that writes a board's mode.
    beads_service.write_board_mode(
        beads_dir, shared_server=False, address=(target_host, target_port))


def revert_to_embedded(beads_dir: Path, *, original_mode: str = "embedded"
                       ) -> None:
    """Put a board back, through the same writer.

    ``bd config set dolt.shared-server false`` is NOT usable here: it opens
    the database first, so on a board whose server is gone it exits 0 having
    written nothing (measured 2026-11-20). A revert that silently does
    nothing is the worst failure mode available, so this writes the files.
    """
    beads_service.write_board_mode(Path(beads_dir), shared_server=False)


def compare(before: BoardCounts, after: BoardCounts) -> Dict[str, int]:
    """The acceptance test: every axis must be equal.

    Row count alone is what let 8 tombstones vanish unremarked (claunch-a75yp).
    Edges are their own axis because the export does not carry them.
    """
    return before.diff(after)


def export_rows_to_file(rows: Sequence[dict], path: Path) -> None:
    """Write the export the new board will be filled from.

    Written from the rows ALREADY read for the plan, so the file and the
    counts describe the same read. Re-exporting after the backup moves the
    board aside would read the directory this function's caller just moved.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
