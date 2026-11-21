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


def count_board(beads_dir: Path, export_rows: Sequence[dict]) -> BoardCounts:
    """Count one board on all four axes, from the export rows alone.

    Every axis comes from the same source. ``bd export --all`` emits each
    row's outbound dependency records (``issue_id`` is the source,
    ``depends_on_id`` the target), so edges no longer need their own
    command.

    That command was ``bd dep list``, and it cannot survive a large board.
    Measured 2026-11-21 on the ``claunch`` board (3495 issues, 999 rows with
    dependencies): n=1 id took 2.2s, n=20 took 20.7s, and the executor's
    40-id chunk took 69.3s idle and over 300s under the daemon's read load --
    which timed out the dry run. The whole ``bd export --all`` took 12.0s.

    The counts are equal, measured rather than assumed: over a seeded sample
    of 25 live-source ids, ``dep list`` answered 30 records and the export's
    ``dependencies`` for those same rows answered 30, element-wise identical.

    ``beads_dir`` is kept in the signature only because callers build it from
    a board ref; nothing is read from it. Neither is ``bd`` run.
    """
    tombstones = sum(1 for r in export_rows
                     if (r.get("status") or "").lower() == TOMBSTONE)
    comments = sum(len(r.get("comments") or []) for r in export_rows)
    # An edge counts only when BOTH ends are live, on both sides of the
    # compare. ``bd import`` skips an edge naming a tombstone at either end,
    # so counting one would fail a board that is behaving as designed; this
    # is the same rule :func:`rebuild_axes` applies to the rebuilt side.
    tombstoned = {r.get("id") for r in export_rows
                  if (r.get("status") or "").lower() == TOMBSTONE}
    live = [r for r in export_rows
            if isinstance(r.get("id"), str) and r["id"]
            and r["id"] not in tombstoned]
    edges = 0
    for row in live:
        for dep in row.get("dependencies") or []:
            if dep.get("issue_id") in tombstoned:
                continue
            if dep.get("depends_on_id") in tombstoned:
                continue
            edges += 1
    return BoardCounts(issues=len(export_rows), comments=comments,
                       edges=edges, tombstones=tombstones)


def plan_migration(
    ref: beads_db.BoardRef, *, target_host: str, target_port: int,
    backup_root: Path, export_rows: Sequence[dict],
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
    counts = count_board(beads_dir, export_rows)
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
            f"stop bd against this board, then move {backup} back over "
            f"{beads_dir} (mv, not cp -- Dolt is corrupt by copy; the backup "
            f"is the WHOLE .beads directory, so the restore is one move)",
            f"then confirm the board reads embedded again: "
            f"'claunch beads list' must show the rows, and no dolt: block is "
            f"left in {beads_dir / 'config.yaml'} ('bd config set "
            f"dolt.shared-server false' is NOT the way -- it exits 0 and "
            f"writes nothing when the server is unreachable, measured)",
        ],
    )


def _run(argv: List[str], cwd: str, timeout: float = 300.0,
         env: Optional[dict] = None) -> Tuple[int, str, str]:
    """Fork ``bd`` and answer ``(code, stdout, stderr)``.

    ``errors="replace"`` and explicit utf-8 for the reason
    ``cli_beads._subprocess_runner`` gives: a Korean title read with the
    locale codec kills the reader thread and the caller judges a partial
    stdout.

    ``env`` is merged over the inherited environment, not substituted for
    it: the isolated exercise adds ``BEADS_DOLT_PORT``, and bd still needs
    ``HOME``/``PATH`` from the caller.
    """
    if env:
        import os
        env = {**os.environ, **env}
    proc = subprocess.run(
        argv, cwd=cwd, check=False, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout, env=env,
    )
    return proc.returncode, proc.stdout, proc.stderr


#: The subject ``bd`` uses when its init writes a commit of its own. It is a
#: string in the binary (``strings $(command -v bd) | grep`` finds exactly one),
#: so a new commit carrying it was made BY bd, not by a git hook and not by a
#: person. Measured on real migrations 2026-11-21: gds5 ``3ad16be``, gds6
#: ``23d6014d``, claunch ``f139f7dc0``, all on the current branch within seconds
#: of the init.
INIT_COMMIT_SUBJECT = "bd init: initialize beads issue tracking"


@dataclass(frozen=True)
class RepoState:
    """What ``bd init`` must not change about the repository it runs in.

    ``exclude_path`` is resolved through git, not assumed: in a LINKED
    worktree ``--git-path info/exclude`` answers the COMMON directory's file
    (measured 2026-11-21: a worktree answered
    ``<main>/.git/info/exclude``). Taking it from git keeps the snapshot and
    the restore on the same file the init will actually touch.
    """

    head: str
    hooks_path: str
    exclude_path: str = ""


def repo_state(cwd: str, runner: Callable = _run) -> Optional[RepoState]:
    """HEAD, ``core.hooksPath`` and the exclude file of the repo at ``cwd``.

    ``None`` means "not a git repository" and is not an error: a board need
    not live in one, and a guard that demanded git would refuse those boards.
    ``git`` is not ``bd``, so this does not go through ``runner``'s env merge.
    """
    code, out, _ = runner(["git", "-C", cwd, "rev-parse", "HEAD"], cwd)
    if code != 0:
        return None
    head = out.strip()
    code, out, _ = runner(["git", "-C", cwd, "config", "--local",
                           "core.hooksPath"], cwd)
    hooks = out.strip() if code == 0 else ""
    code, out, _ = runner(["git", "-C", cwd, "rev-parse", "--git-path",
                           "info/exclude"], cwd)
    exclude = out.strip() if code == 0 else ""
    if exclude and not Path(exclude).is_absolute():
        exclude = str(Path(cwd) / exclude)
    return RepoState(head=head, hooks_path=hooks, exclude_path=exclude)


def snapshot_exclude(state: Optional[RepoState]) -> Optional[bytes]:
    """The exclude file's bytes, or ``None`` when the file is absent.

    ``None`` and ``b""`` are different answers and the restore depends on the
    difference: bd appends to a file it finds and CREATES one it does not, so
    "was absent" has to be restorable by deleting, not by writing empty.
    """
    if state is None or not state.exclude_path:
        return None
    path = Path(state.exclude_path)
    try:
        return path.read_bytes()
    except OSError:
        return None


def restore_exclude(state: Optional[RepoState],
                    snapshot: Optional[bytes]) -> Optional[str]:
    """Put the exclude file back exactly; answer a problem or ``None``.

    ``--stealth`` appends repo-wide hides to this file (measured: ``.beads/``,
    ``.claude/settings.local.json``, ``.dolt/``, ``*.db``, ``*.gate.lock*``).
    Restoring the exact bytes is how the migration stops the commit without
    leaving the operator's repo hiding its own files.
    """
    if state is None or not state.exclude_path:
        return None
    path = Path(state.exclude_path)
    try:
        if snapshot is None:
            if path.exists():
                path.unlink()
        else:
            if not path.exists() or path.read_bytes() != snapshot:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(snapshot)
    except OSError as exc:
        return f"could not restore {path}: {exc}"
    return None


def init_side_effects(before: Optional[RepoState], cwd: str,
                      runner: Callable = _run) -> List[str]:
    """What the init changed that it had no business changing.

    Empty means clean. Each entry is a sentence for the failure message; the
    caller raises rather than repairing, because a commit bd made is the
    operator's history and unwinding it silently is worse than stopping.

    Two things are checked and they are separate: a NEW COMMIT whose subject
    is :data:`INIT_COMMIT_SUBJECT` (bd wrote it), and a changed
    ``core.hooksPath`` (bd pointed the repo's hooks at its own directory).
    The first is the damaging one -- a migration is not supposed to author
    history -- and the second is how the damage usually arrives.
    """
    if before is None:
        return []
    after = repo_state(cwd, runner=runner)
    if after is None:
        return []
    problems: List[str] = []
    if after.head != before.head:
        # Ask which commits appeared, not just that HEAD moved: a person
        # committing during a long migration is possible, and blaming bd for
        # it would be wrong. Only bd's own subject is reported.
        code, out, _ = runner(
            ["git", "-C", cwd, "log", "--format=%H %s",
             f"{before.head}..{after.head}"], cwd)
        rows = [r for r in out.splitlines() if r.strip()]
        bds = [r for r in rows
               if r.split(" ", 1)[-1].strip() == INIT_COMMIT_SUBJECT]
        if bds:
            problems.append(
                f"bd init committed to this repository: "
                f"{len(bds)} commit(s) on top of {before.head[:12]}, "
                f"first {bds[0].split(' ')[0][:12]} ({INIT_COMMIT_SUBJECT!r}). "
                f"The migration does not author history; the commit is still "
                f"there and this run did not reset it")
        elif rows:
            problems.append(
                f"HEAD moved during bd init ({before.head[:12]} -> "
                f"{after.head[:12]}, {len(rows)} commit(s)) without bd's "
                f"subject; not attributed to the migration")
    if after.hooks_path != before.hooks_path:
        problems.append(
            f"bd init changed core.hooksPath "
            f"({before.hooks_path or 'unset'!r} -> "
            f"{after.hooks_path or 'unset'!r}); the repository's hooks now "
            f"point at the board's own directory")
    return problems


def exclude_problem(before: Optional[RepoState],
                    snapshot: Optional[bytes]) -> Optional[str]:
    """Whether the exclude file came back to exactly what it was.

    Checked AFTER the restore, so this reports a restore that did not take
    (a read-only file, a concurrent writer) rather than the stealth write the
    restore already undid. ``None`` snapshot means the file did not exist and
    must not exist now.
    """
    if before is None or not before.exclude_path:
        return None
    path = Path(before.exclude_path)
    try:
        now = path.read_bytes() if path.exists() else None
    except OSError as exc:
        return f"could not read {path} after the restore: {exc}"
    if now == snapshot:
        return None
    return (
        f"the exclude file {path} did not come back to its snapshot "
        f"({'absent' if snapshot is None else f'{len(snapshot)} bytes'} before, "
        f"{'absent' if now is None else f'{len(now)} bytes'} now); bd init's "
        f"repo-wide hides are still in place")


#: The two artifacts a plain ``bd init`` leaves behind about a git ``origin``
#: it finds: a ``sync: remote:`` block in ``.beads/config.yaml`` and a Dolt
#: remote named ``origin``. Measured 2026-11-21 (bd 1.3.4): plain init writes
#: both, and ``--stealth`` writes neither -- but that is stealth's SIDE EFFECT,
#: not a stated contract, so the guard pins it rather than trusting it.
def _gated_init(argv: List[str], cwd: str, *, runner: Callable = _run,
                env: Optional[dict] = None,
                pauser=None) -> Tuple[int, str, str]:
    """Run the board-creating ``bd init`` through the shared-server gate.

    The executor is the CLI-side caller the gate was built for: it runs in a
    session's shell, not in the daemon, so its pauser is
    :class:`beads_gate.CliPauser` and the daemon does the stopping.

    A :class:`beads_gate.GateRefused` becomes a ``(1, "", message)`` answer
    rather than an exception, so the caller's existing non-zero branch gives
    its own ``MigrationError`` with the revert behind it. Raising through
    would skip the revert that the executor promises on every failure.
    """
    from . import beads_gate

    try:
        return beads_gate.run_init(
            lambda: runner(argv, cwd, env=env),
            pauser=pauser or beads_gate.pauser_for_cli())
    except beads_gate.GateRefused as exc:
        return 1, "", str(exc)


def _config_get(db: str, cwd: str, key: str, runner: Callable,
                env: Optional[dict] = None) -> Tuple[int, str, str]:
    """``bd config get <key>`` as ``(code, stdout, stderr)``."""
    return runner([cli_beads.BINARY, "--db", db, "config", "get", key], cwd,
                  env=env)


def _is_remote_url(field: str) -> bool:
    """Whether a token names a remote target rather than a name or a banner.

    Matching the URL SHAPE, not a list of remote names, is what makes the
    guard bite on any name: a remote called ``backup`` is as much a sync
    target as one called ``origin``. It is also what lets "No remotes
    configured." and bd's promo banner fall out without a denylist that would
    rot the next time the wording changes.
    """
    return ("://" in field
            or field.startswith(("file:", "git+", "aws:", "gs:", "s3:")))


def _remote_rows(out: str) -> List[str]:
    """The rows of ``bd dolt remote list`` that name a remote target."""
    rows = []
    for line in out.splitlines():
        fields = line.split()
        # A remote row is "<name> <url>"; the name may be padded. A banner or
        # prose line has no field that looks like a URL.
        if len(fields) >= 2 and any(_is_remote_url(f) for f in fields[1:]):
            rows.append(line.strip())
    return rows


def sync_remote_problems(beads_dir: Path, db: Path,
                         runner: Callable = _run,
                         env: Optional[dict] = None) -> List[str]:
    """Whether the new board still names a sync remote or registers one.

    Both questions are asked of ``bd``, not of the files: the config value has
    more than one spelling (``config.yaml``, the database, the environment) and
    ``bd dolt remote list`` is the only answer that covers all of them.

    **A failed question is a problem, not a pass.** This runs right after an
    init that just succeeded; if bd cannot answer here, the guard has learned
    nothing and saying so is the only honest answer. Failing open would leave
    exactly the silent regression the guard exists to prevent.
    """
    problems: List[str] = []
    cwd = str(Path(beads_dir).parent)
    code, out, err = _config_get(str(db), cwd, "sync.remote", runner, env)
    if code != 0:
        problems.append(
            f"could not verify sync.remote on the new board (rc={code}): "
            f"{(err or out or '').strip()[:300]}")
    elif out.strip() and "not set" not in out.lower():
        problems.append(
            f"bd init left sync.remote set on the new board "
            f"({out.strip()!r}); a migration does not enrol the board in git "
            f"sync")
    # ``env`` carries ``BEADS_DOLT_PORT``: without it these would ask the
    # MACHINE's server about a board that lives on the throwaway one.
    code, out, err = runner(
        [cli_beads.BINARY, "--db", str(db), "dolt", "remote", "list"], cwd,
        env=env)
    if code != 0:
        problems.append(
            f"could not verify the new board's Dolt remotes (rc={code}): "
            f"{(err or out or '').strip()[:300]}")
    else:
        named = _remote_rows(out)
        if named:
            problems.append(
                f"bd init registered a Dolt remote on the new board "
                f"({'; '.join(named[:3])}); a migration does not give the "
                f"board a sync target")
    return problems


def export_rows(beads_dir: Path, runner: Optional[Callable] = None,
                ) -> List[dict]:
    """``bd export --all`` parsed into rows.

    ``--all`` rather than the default: the default EXCLUDES infrastructure
    beads and memories, and a migration that silently drops them is the
    failure this whole module exists to prevent.

    ``runner`` defaults to :func:`_run` looked up at CALL time, not bound at
    definition time. A default argument would capture the original function
    object, so patching ``_run`` (the way every test here stubs ``bd``)
    would silently leave this function forking the real binary.
    """
    if runner is None:
        runner = _run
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


#: What ``.beads/`` holds that is NOT the database, and that must survive the
#: rebuild. Measured against a fresh ``bd init`` (2026-11-20): bd regenerates
#: ``README.md``, ``.gitignore``, ``.local_version``, ``hooks/``,
#: ``metadata.json``, ``config.yaml`` and -- for a shared-server board --
#: ``dolt-server.port``, so those come from the new init. The rest is the
#: board's own content and is moved across:
#:
#: * ``policy.yaml`` -- claunch's custom workflow statuses. Losing it makes
#:   every ``--status in_review`` filter fail, silently.
#: * ``issues.jsonl`` / ``.auto-import-issues.jsonl`` -- the export the
#:   daemon and viewers read.
#: * ``backup/`` -- bd's own backup state; dropping it re-syncs from scratch.
#: * lock files are NOT carried: they name processes that will not exist.
CARRIED_ENTRIES = (
    "policy.yaml",
    "issues.jsonl",
    ".auto-import-issues.jsonl",
    "backup",
)

#: Names a fresh ``bd init`` produces. Listed so a test can assert the two
#: sets together are exhaustive -- an entry that is neither carried nor
#: regenerated would be dropped without a word.
REGENERATED_ENTRIES = (
    "README.md",
    ".gitignore",
    ".local_version",
    "hooks",
    "metadata.json",
    "config.yaml",
    "dolt-server.port",
)


def issue_ids(export_path: Path) -> List[str]:
    """Every issue id in an export file, in file order.

    A missing file answers ``[]`` rather than raising: the prefix is a
    convenience derived from the rows, and a caller that has no export file
    in hand (a test driving the argv, a retry after the import began) must
    still be able to build the command. The import itself will fail loudly
    if the file is not there, which is where that belongs.
    """
    ids = []
    try:
        fh = Path(export_path).open(encoding="utf-8")
    except OSError:
        return ids
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            if isinstance(row.get("id"), str) and row["id"]:
                ids.append(row["id"])
    return ids


def prefix_from_ids(ids: Sequence[str], board_name: str) -> str:
    """The issue prefix the board ALREADY uses, or a fresh one for a name.

    **The prefix must not change.** ``bd init --prefix NAME`` mints the ids
    of everything created afterwards, so a rebuild that names the workspace
    instead of the board's own prefix renames the board's identity: measured
    2026-11-20, ``shelter-zero``'s rows are ``sz-*`` while
    ``prefix_for("shelter-zero")`` is ``shelter-zero``, and an import into a
    board initialised that way leaves old ids and new ids living side by
    side (``['shelter-zero-xhq', 'sz-9ki']``). Ids are how every other
    system -- the daemon, the mesh, commits, this board's own comments --
    names an issue, so changing them is data loss with extra steps.

    ``bd`` splits an id at the LAST ``-``: ``claunch-5cijd.7.1.1`` is prefix
    ``claunch``, and ``gds-gk3`` is prefix ``gds``. A dot is part of the
    suffix, not the prefix -- measured on all four registered boards.

    A board with no rows has no prefix to keep, and the name-derived one is
    then the honest answer.
    """
    seen = set()
    for issue_id in ids:
        if "-" in issue_id:
            seen.add(issue_id.rsplit("-", 1)[0])
    if len(seen) == 1:
        return seen.pop()
    return beads_db.prefix_for(board_name)


def backup_board(beads_dir: Path, backup_dir: Path,
                 mover: Callable[[str, str], None]) -> List[str]:
    """Move the board's ``.beads`` directory aside, whole.

    **The WHOLE directory, not ``embeddeddolt``.** Moving only the Dolt
    directory leaves ``metadata.json`` and ``config.yaml`` behind, and a
    ``bd init`` on a directory that already describes itself refuses:
    measured 2026-11-20, ``bd init --shared-server`` answered "This
    workspace is already initialized ... Aborting." So the rebuild needs an
    empty ``.beads``, which means the whole thing moves.

    ``mv`` and not ``cp``: a copied Dolt directory is corrupt (measured --
    the noms chunk store and the manifest do not survive a copy), and a
    backup you cannot restore from is worse than none. ``mover`` is injected
    so a test never moves a real board.

    Answers the entries that were moved. The callers carry the non-database
    ones back (see :data:`CARRIED_ENTRIES`); doing it here would mean this
    function both moves the backup and edits it.

    The board must be STOPPED first. Nothing here enforces that -- a live
    ``bd`` holds the Dolt lock, and the operator is the one who knows
    whether a session is reading it.
    """
    beads_dir = Path(beads_dir)
    backup_dir = Path(backup_dir)
    backup_dir.parent.mkdir(parents=True, exist_ok=True)
    if backup_dir.exists():
        raise MigrationError(
            f"refusing to overwrite an existing backup at {backup_dir}; "
            f"move it aside or name another target")
    if not (beads_dir / beads_db.DOLT_DIR_NAME).is_dir():
        raise MigrationError(
            f"{beads_dir / beads_db.DOLT_DIR_NAME} is not there -- this "
            f"board has no embedded Dolt directory to move")
    entries = sorted(p.name for p in beads_dir.iterdir())
    mover(str(beads_dir), str(backup_dir))
    return entries


def carry_over(backup_dir: Path, beads_dir: Path,
               entries: Sequence[str] = CARRIED_ENTRIES,
               mover: Callable[[str, str], None] = None) -> List[str]:
    """Put the board's own files back into the freshly made ``.beads``.

    **Everything in** :data:`CARRIED_ENTRIES` **that the backup has.** A
    board that never had a ``policy.yaml`` is not made to grow one here --
    what bd generated stays.

    The move is one entry at a time so that one failure costs one file
    rather than the whole carry: the caller is already in an error path when
    this runs, and a half-carried board that still reports which entries
    landed is more useful than an exception that names nothing.

    ``mover`` is injected for the same reason as :func:`backup_board`.
    """
    mover = mover or (lambda src, dst: __import__("shutil").move(src, dst))
    backup_dir = Path(backup_dir)
    beads_dir = Path(beads_dir)
    moved = []
    for name in entries:
        source = backup_dir / name
        if not source.exists():
            continue
        target = beads_dir / name
        if target.exists():
            # bd regenerated it (hooks/, .gitignore). The board's own copy
            # wins: the operator may have edited a hook.
            target.rename(target.with_name(target.name + ".bd-new"))
        mover(str(source), str(target))
        moved.append(name)
    return moved


def import_into_server(beads_dir: Path, export_path: Path, *,
                       target_host: str, target_port: int,
                       runner: Callable = _run, pauser=None) -> None:
    """Create the board on the shared server and fill it from the export.

    **``--shared-server``, not ``--server``.** Measured 2026-11-20, running
    the executor's original sequence end to end on an isolated board:

    ``bd init --server --server-port N`` creates the database in the
    BOARD's own data root (``<board>/.beads/dolt/<db>``) and starts a
    per-board server on that port. ``dolt.shared-server: true`` -- what the
    switch writes immediately after -- moves bd's data root to
    ``~/.beads/shared-server/dolt``. The rows were left behind, and every
    read after the switch failed with ``Dolt server unreachable at
    127.0.0.1:3308``. The two steps cannot both be right.

    ``--shared-server`` keeps them consistent because bd itself writes BOTH
    mode files and puts the database where the shared server reads it
    (measured: the board keeps no local ``dolt/`` directory at all). The
    port comes from the machine's shared-server pin, so ``target_port`` is
    used only to pick the port when an isolated exercise names one --
    ``BEADS_DOLT_PORT`` in the environment, not an argv, because nothing in
    ``bd init`` sets the *client's* port for a shared server.
    """
    beads_dir = Path(beads_dir)
    root = str(beads_dir.parent)
    db = beads_dir / "beads.db"
    # The CLIENT's port has to name the server that is actually up. bd
    # resolves a shared-server client's port from its own pin, and in an
    # isolated exercise that pin is the throwaway port, so the environment
    # is what carries it (`BEADS_DOLT_PORT`); with `bd init` no argv does.
    # Measured 2026-11-20: a second board onto a running isolated shared
    # server refused with "auto-start started a repo-local server on port
    # 3399 instead, but bd will not silently write to it" until the client
    # port was pointed at 3399.
    env = None
    # **``--db`` STAYS, and the trap it creates is cleaned up below.**
    # Dropping it was the obvious fix for the empty ``beads.db/`` it leaves
    # (measured 2026-11-20), but it is the pin that stops bd walking up: on
    # the same day, a board root that is a SUBDIRECTORY of a repo which
    # already has a board made ``bd init`` reach the repo's board and refuse
    # with "This workspace is already initialized" -- leaving the requested
    # ``.beads`` empty. shelter-zero lives exactly there
    # (``gds6/data/workspaces/shelter-zero`` inside ``gds6``). ``BEADS_DIR``
    # is not an alternative pin: it breaks workspace discovery in
    # shared-server mode (on record).
    init = [cli_beads.BINARY, "--db", str(db), "init",
            "--non-interactive", "--shared-server",
            # **The migration does not set up an agent environment.** Measured
            # 2026-11-21, bd 1.3.4, isolated repos: without these two flags
            # ``bd init`` writes ``.agents/`` ``.codex/`` ``.cursor/``
            # ``.claude/settings.json`` ``AGENTS.md`` ``CLAUDE.md`` and points
            # ``core.hooksPath`` at ``.beads/hooks``. ``--skip-agents`` alone
            # still rewrites hooksPath; ``--setup-exclude`` stops neither.
            # A board migration on three real boards (gds5, gds6, claunch)
            # also left a commit behind, so the guard below is what reports
            # that -- these flags remove the hooksPath change and the files,
            # and the commit is not measured to depend on them.
            "--skip-agents", "--skip-hooks",
            # **The only measured stopper for the commit.** bd init commits
            # ``bd init: initialize beads issue tracking`` to whatever branch
            # is checked out (measured on gds5 3ad16be, gds6 23d6014d, claunch
            # f139f7dc0). Every skip-flag combination still commits (measured:
            # neither / --skip-hooks / --skip-agents / both, 1 commit each);
            # ``--stealth`` is 0. It pays by appending repo-wide hides to
            # ``.git/info/exclude``, which the caller snapshots and restores.
            "--stealth",
            "--prefix", prefix_from_ids(issue_ids(Path(export_path)),
                                        Path(root).name)]
    if target_port and target_port != beads_service.SHARED_PORT:
        # **Both, and they do different jobs.** Measured 2026-11-20:
        # ``--server-port`` is what tells bd's own auto-start WHERE to bring
        # the shared server up (dropping it makes the port an env-only
        # claim, and bd answers "Shared Dolt server configured at port 3397
        # is unreachable; auto-start started a repo-local one" -- it does
        # not start a shared server on a port only the environment names).
        # ``BEADS_DOLT_PORT`` is what the client of a LATER command uses,
        # and those later commands have no argv of ours.
        init += ["--server-port", str(target_port)]
        env = {"BEADS_DOLT_PORT": str(target_port)}
    # Snapshot the repo BEFORE the init so the guard can say what it changed.
    # Taken unconditionally (``None`` when the board is not in a git repo) --
    # a board need not live in one, and the guard must not refuse those.
    repo_before = repo_state(root)
    # ``--stealth`` is what stops bd init committing (measured 2026-11-21:
    # 0 commits with it, 1 without, under every skip-flag combination). It
    # pays for that by appending repo-wide hides to ``.git/info/exclude``
    # (``.beads/``, ``.claude/settings.local.json``, ``.dolt/``, ``*.db``,
    # ``*.gate.lock*``). The snapshot is taken HERE and restored in the
    # ``finally`` so neither a refusal nor a raise can leave the operator's
    # repo hiding its own files.
    exclude_before = snapshot_exclude(repo_before)
    restore_failure: Optional[str] = None
    try:
        code, stdout, stderr = _gated_init(init, root, runner=runner, env=env,
                                           pauser=pauser)
    finally:
        # A raise from the gate must still restore: the init may have written
        # the file before failing. Restoring twice is harmless (it compares
        # bytes), so the success path does not need its own call.
        restore_failure = restore_exclude(repo_before, exclude_before)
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
    # A SUCCESSFUL init leaves the same empty ``beads.db`` DIRECTORY that a
    # refused one does -- ``--db`` is a pin, and bd creates the path it was
    # given even though a shared-server board keeps its database in the
    # shared root. Measured 2026-11-20 on a live board (gds5) and in
    # isolation: the directory exists, is empty, and no READ recreates it
    # (``list``/``export``/``show``/``count`` all leave it absent). So it is
    # removed here, once, right after the init that made it.
    _discard_failed_init(db)
    # **What the init did to the REPOSITORY, checked before anything else is
    # trusted.** The board is built; if bd also committed to the operator's
    # history or pointed their hooks at the board's directory, that is
    # reported NOW, while the caller can still revert the whole board, and it
    # is never repaired here -- unwinding a commit silently is worse than
    # stopping. Measured on three real boards 2026-11-21 (gds5, gds6,
    # claunch): each left a ``bd init: initialize beads issue tracking``
    # commit behind.
    problems = init_side_effects(repo_before, root)
    if restore_failure:
        problems.append(restore_failure)
    exclude_after = exclude_problem(repo_before, exclude_before)
    if exclude_after:
        problems.append(exclude_after)
    problems.extend(sync_remote_problems(beads_dir, db, runner, env))
    if problems:
        raise MigrationError(
            "the board was created but bd init changed the repository: "
            + "; ".join(problems))
    # The declarations first: without them the import aborts at the first
    # custom-status row. Same sequence the rebuild path uses.
    #
    # ``declaration_commands`` rather than ``config_plan``: it ASKS the board
    # what it already declares and writes the UNION. ``bd config set``
    # replaces the key, so the unconditional plan would delete a status list
    # this board carried -- measured 2026-11-20. On a rebuilt board the list
    # is normally empty, but the union costs one extra ``config get`` and
    # cannot lose anything.
    ref = beads_db.BoardRef(name=Path(root).name, db=str(db), root=root)
    probe = lambda argv, cwd, **kw: runner(argv, cwd, env=env)  # noqa: E731
    for cmd in cli_beads.declaration_commands(ref, probe):
        code, stdout, stderr = runner(cmd, root, env=env)
        if code != 0:
            raise MigrationError(
                f"declaring statuses on the new board failed "
                f"({code}): {(stderr or stdout or '').strip()[:400]}")
    # ``--db`` here too: it is the same pin, and it is what makes the import
    # land on the board the init just made rather than on whatever bd finds
    # by walking up (measured: a board that is a subdirectory of a repo with
    # its own board reached the repo's).
    code, stdout, stderr = runner(
        [cli_beads.BINARY, "--db", str(db), "import", "--allow-stale",
         "-i", str(export_path)], root, env=env)
    if code != 0:
        raise MigrationError(
            f"importing into the new board failed ({code}): "
            f"{(stderr or stdout or '').strip()[:400]}")


def tombstone_ids(export_path: Path) -> List[str]:
    """The ids whose status is ``tombstone`` in an export file."""
    ids = []
    try:
        fh = Path(export_path).open(encoding="utf-8")
    except OSError:
        return ids
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            issue = row.get("id")
            if isinstance(issue, str) and issue and \
                    (row.get("status") or "").lower() == TOMBSTONE:
                ids.append(issue)
    return ids


def rewrite_tombstones_as_closed(export_path: Path, path: Path) -> int:
    """Write the export again with every tombstone's status set to ``closed``.

    ``bd import`` SKIPS a row whose status is ``tombstone`` -- measured
    2026-11-20: importing an export whose only row was a tombstone answered
    "Imported 0 issues" and the board stayed empty. So the row has to arrive
    as something bd imports, and ``closed`` is the status a tombstone is
    reachable from: ``bd update <id> --status tombstone`` accepts it (with
    the status declared custom, which ``cli_beads.config_plan`` already
    does).

    Answers how many rows were rewritten. The file is a copy: the backup
    keeps the original export, which is the record of what the board held.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rewritten = 0
    with Path(export_path).open(encoding="utf-8") as src, \
            path.open("w", encoding="utf-8") as dst:
        for line in src:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            if (row.get("status") or "").lower() == TOMBSTONE:
                row["status"] = "closed"
                rewritten += 1
            dst.write(json.dumps(row, ensure_ascii=False) + "\n")
    return rewritten


def restore_tombstones(beads_dir: Path, ids: Sequence[str], *,
                       runner: Callable = _run, env: Optional[dict] = None
                       ) -> None:
    """Move rows imported as ``closed`` back to ``tombstone``.

    **The second pass the plan used to only describe.** ``bd import`` cannot
    carry a tombstone (see :func:`rewrite_tombstones_as_closed`), so the
    count after a single import is ALWAYS short by the tombstones -- and
    ``compare`` is strict, so a board with any tombstone could never pass.

    Every id is attempted before anything is raised: the caller is about to
    compare, and a partial second pass would report a difference that says
    "the import lost rows" when the truth is "one update failed". The error
    names the ids that did not come back.
    """
    db = Path(beads_dir) / "beads.db"
    root = str(Path(beads_dir).parent)
    failed = []
    for issue_id in ids:
        code, stdout, stderr = runner(
            [cli_beads.BINARY, "--db", str(db), "update", issue_id,
             "--status", TOMBSTONE], root, env=env)
        if code != 0:
            failed.append(f"{issue_id}: "
                          f"{(stderr or stdout or '').strip()[:120]}")
    if failed:
        raise MigrationError(
            "restoring the tombstoned rows failed, so the board holds fewer "
            "rows than the backup: " + "; ".join(failed))


def discard_empty_db_dir(db: Path) -> bool:
    """Remove the empty ``beads.db`` DIRECTORY a ``bd init`` leaves behind.

    **``rmdir``, not ``rmtree``.** ``rmdir`` is atomic with respect to the
    directory being empty -- the kernel refuses it if anything appeared
    between the check and the call -- so there is no window in which a file
    written by a concurrent ``bd`` is deleted along with the shell. A
    migration tool that deletes a boarded directory is a worse bug than the
    one this cleans up after, and "I checked it was empty a moment ago" is
    not the same guarantee.

    **Two callers, one shape.** ``--db`` is a pin, so a shared-server init
    creates the path it was given even though the database goes to the
    shared root; and an embedded init leaves no ``beads.db`` at all
    (measured 2026-11-20: the directory is absent and data sits in
    ``embeddeddolt/``). Calling this on either is safe and does nothing on
    the second -- which is why the *rebuild* path can call it unconditionally
    without first asking which mode bd chose.

    Answers whether a directory was removed. Any failure is swallowed: this
    runs on an error path, where losing the original refusal's message to a
    cleanup error would be strictly worse.
    """
    db = Path(db)
    if not db.is_dir():
        return False
    try:
        db.rmdir()
    except OSError:
        return False
    return True


#: Kept as the name the migration's own error path uses; same function.
_discard_failed_init = discard_empty_db_dir


#: The axes a rebuild must hold. Tombstones are deliberately NOT among them
#: (user decision th-820326 m-e7f2f85a): ``bd import`` skips them, and the
#: rebuild reports how many it dropped instead of failing.
REBUILD_AXES = ("issues", "comments", "edges")


def rebuild_axes(rows: Sequence[dict]) -> Dict[str, int]:
    """What a PLAIN import of ``rows`` is expected to produce, per axis.

    Counted from the side bd will actually keep, so the compare is strict
    without ever demanding that import do something it does not do. Two
    measured facts set the shape (2026-11-21, isolated embedded boards):

    * ``bd import`` skips a row whose status is ``tombstone``, so that row's
      comments are gone with it. ``issues`` and ``comments`` therefore count
      the non-tombstone rows only.
    * ``bd import`` also skips an EDGE with a tombstone at EITHER end -- its
      own words are ``Skipped dependency: px-live -> px-dead: target not
      found`` -- so an edge is counted only when both endpoints are live.

    Counting the naive way would fail every board that has an edge touching
    a tombstone, which is correct behaviour for a rebuild that does not
    carry tombstones. Anything ELSE missing is a real loss, and the compare
    fails on it.
    """
    tombstoned = {r.get("id") for r in rows
                  if (r.get("status") or "").lower() == TOMBSTONE}
    kept = [r for r in rows if r.get("id") not in tombstoned]
    edges = 0
    for row in kept:
        for dep in row.get("dependencies") or []:
            if dep.get("depends_on_id") in tombstoned:
                continue
            if dep.get("issue_id") in tombstoned:
                continue
            edges += 1
    return {
        "issues": len(kept),
        "comments": sum(len(r.get("comments") or []) for r in kept),
        "edges": edges,
    }


def edges_lost_with_tombstones(rows: Sequence[dict]) -> int:
    """How many edges the rebuild drops because a tombstone is at one end.

    Reported beside :func:`count_tombstones`, never a failure: bd skips both
    the tombstone row and every edge that names it, which is the behaviour
    the scope decision accepts.
    """
    tombstoned = {r.get("id") for r in rows
                  if (r.get("status") or "").lower() == TOMBSTONE}
    dropped = 0
    for row in rows:
        for dep in row.get("dependencies") or []:
            if dep.get("issue_id") in tombstoned or \
                    dep.get("depends_on_id") in tombstoned:
                dropped += 1
    return dropped


def compare_rebuild_axes(before: Dict[str, int],
                         after: Dict[str, int]) -> Dict[str, int]:
    """``before`` minus ``after`` on each rebuild axis. Zero is the pass."""
    return {axis: before.get(axis, 0) - after.get(axis, 0)
            for axis in REBUILD_AXES}


def count_tombstones(rows: Sequence[dict]) -> int:
    """How many rows the rebuild will drop -- reported, never a failure."""
    return sum(1 for r in rows
               if (r.get("status") or "").lower() == TOMBSTONE)


def switch_to_server(beads_dir: Path, *, target_host: str, target_port: int,
                     shared_server: bool = True) -> None:
    """Bring a board onto the shared server -- by VERIFYING, when bd already did it.

    **bd writes the mode; claunch checks it.** ``bd init --shared-server``
    writes ``config.yaml``'s ``dolt.shared-server: true`` AND
    ``metadata.json``'s ``dolt_mode: server`` itself (measured 2026-11-20 on
    a fresh shared-server board: both files, matching). So the rebuild path
    does not need a writer at all -- it needs to confirm the mode, and to
    fail loudly if the two files ever disagree, because a moved board whose
    mode is half-written is one bd and claunch read differently.

    **The hierarchy, stated so the single-writer rule stays true.** claunch
    CODE has exactly one writer, ``beads_service.write_board_mode`` (the AST
    test in ``tests/test_beads_shared_server_switch.py`` enforces it).
    ``bd`` is not claunch code: when bd writes a board's mode as part of
    ``bd init``, the invariant "both files, always" is held by bd, and what
    claunch owes is the check that bd held it. A test that forbade the
    second writer by looking for a write INSIDE claunch could not see bd, so
    the check is what makes the rule complete rather than a hole in it.

    The one case this function still writes is ``shared_server=False`` --
    **TEST-ONLY**, the isolated exercise that needs a throwaway address and
    that bd's ``--shared-server`` cannot express (it writes the machine's
    port and no other). It goes through the same single writer.

    ``target_port`` in the production branch is used for the failure
    message only: bd resolves the shared port from its own pin, and a
    claunch-supplied number there would be a second answer to where a board
    went.
    """
    beads_dir = Path(beads_dir)
    if shared_server:
        mode = beads_service.board_board_mode(beads_dir)
        if mode != beads_service.BOARD_SERVER:
            raise MigrationError(
                f"after the rebuild {beads_dir} does not read as a "
                f"shared-server board (got {mode!r}): bd wrote only one of "
                f"the two mode files, so claunch and bd would answer "
                f"differently about this board. The backup still holds the "
                f"embedded board.")
        return
    # Test-only: no yaml key, and the address rides on the same writer so
    # there is still exactly one place claunch writes a board's mode.
    beads_service.write_board_mode(
        beads_dir, shared_server=False, address=(target_host, target_port))


def revert_to_embedded(beads_dir: Path, backup_dir: Optional[Path] = None,
                       *, original_mode: str = "embedded",
                       mover: Callable[[str, str], None] = None) -> None:
    """Put a board back on embedded storage. Two shapes, one meaning.

    **With a backup: the backup IS the board.** The migration moves the
    whole ``.beads`` aside, so the revert is that move reversed -- the new
    ``.beads`` goes away and the backup takes its name. Editing the two mode
    files touches a directory that no longer holds the embedded Dolt
    directory, and a board whose mode says ``embedded`` with no store behind
    it answers "no beads database found", which is the state a revert exists
    to get out of.

    **Without one: the mode files are edited**, through the same single
    writer. That is the only revert available when something half-switched a
    board the caller did not back up.

    ``bd config set dolt.shared-server false`` is NOT usable for either: it
    opens the database first, so on a board whose server is gone it exits 0
    having written nothing (measured 2026-11-20). A revert that silently
    does nothing is the worst failure mode available.
    """
    beads_dir = Path(beads_dir)
    if backup_dir is not None:
        mover = mover or (lambda src, dst: __import__("shutil").move(src, dst))
        backup_dir = Path(backup_dir)
        if not backup_dir.is_dir():
            raise MigrationError(
                f"no backup at {backup_dir} -- refusing a revert that has "
                f"nothing to restore the board from")
        if beads_dir.exists():
            # The rebuild left a NEW .beads where the old one was, so the
            # backup cannot simply be moved in: `shutil.move` onto an
            # existing directory nests it (`bak/.beads`) and the board would
            # still answer from the failed rebuild. The rebuild is moved
            # aside instead of deleted -- it is the evidence of what went
            # wrong, and an operator may still want its export.
            rejected = beads_dir.with_name(beads_dir.name + ".rejected")
            if rejected.exists():
                raise MigrationError(
                    f"refusing the revert: {rejected} already holds an "
                    f"earlier failed rebuild. Move it away and retry.")
            mover(str(beads_dir), str(rejected))
        mover(str(backup_dir), str(beads_dir))
        return
    beads_service.write_board_mode(beads_dir, shared_server=False)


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
