"""The fleet-wide transcript lookup reads the projects directory once, not
once per session (claunch-lrt95.18).

``SessionManager.persist`` runs ``reconcile_models`` on the event loop, and
that asks :func:`ctxsize.for_session` of every live session. A session whose
transcript is not at the address its cwd predicts fell through to
:func:`transcripts.find`, which lists every project directory of the profile
-- 587 of them on the machine where this was seen, 6.4 ms a session. With
some hundreds of such sessions one quick-fork's persist held the loop 2.79 s,
27 of 30 samples inside ``find``.

The lookup a fleet sweep makes now answers from an index of file names that
is re-read only where a directory's mtime moved. These tests pin the count
(one listing of the projects root per pass, however many sessions miss), the
time with a slow disk, and that the index answers what the full scan answers.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from claude_launcher import transcripts
from claude_launcher.daemon import ctxsize
from claude_launcher.daemon import manager as manager_mod
from claude_launcher.daemon.harness import SessionDef

#: The live count the issue names: "세션 N개(예: 2,000)".
SESSIONS = 2000


@pytest.fixture(autouse=True)
def _fresh_caches():
    ctxsize.forget()
    transcripts.forget()
    yield
    ctxsize.forget()
    transcripts.forget()


class _Session:
    def __init__(self, sdef):
        self.sdef = sdef
        self.exited = False
        self.unmapped_model_id = None


def _projects(home_cfg: Path, dirs: int = 20) -> Path:
    root = home_cfg / "projects"
    for n in range(dirs):
        (root / f"-elsewhere-{n}").mkdir(parents=True)
    return root


def _manager(tmp_path: Path, count: int):
    """A manager holding ``count`` live claude sessions none of whose
    transcripts exist -- each one misses the direct address and needs the
    id search."""
    cwd = tmp_path / "work"
    cwd.mkdir(exist_ok=True)
    manager = manager_mod.SessionManager(
        idle_threshold=60.0, scrollback=100, restore_default=True
    )
    for n in range(count):
        sdef = SessionDef(
            name=f"s{n}", harness="claude", cwd=str(cwd), model="opus",
            conversation_id=f"00000000-0000-0000-0000-{n:012d}",
        )
        manager._sessions[sdef.name] = _Session(sdef)
    return manager


def _count_root_listings(monkeypatch, root: Path, delay: float = 0.0):
    """Count (and optionally slow down) listings of the projects root.

    ``Path.iterdir`` lists through ``os.scandir`` too, so the one wrapper
    sees both the old full scan and the index's reading.
    """
    listings = []
    real = os.scandir

    def scandir(path="."):
        if os.fspath(path) == str(root):
            listings.append(path)
            if delay:
                time.sleep(delay)
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    return listings


def test_a_reconcile_pass_lists_the_projects_root_at_most_once(
    home, tmp_path, monkeypatch
):
    """The count the issue asks for: before this change one listing per
    missing session (2,000 here), now at most one per pass."""
    root = _projects(Path(os.environ["CLAUDE_CONFIG_DIR"]))
    manager = _manager(tmp_path, SESSIONS)
    listings = _count_root_listings(monkeypatch, root)

    manager.reconcile_models()

    assert len(listings) <= 1, len(listings)


def test_a_slow_disk_does_not_hold_the_reconcile_pass(home, tmp_path, monkeypatch):
    """The live stall, in small: every listing of the projects root costs
    1 ms, as a cold WSL directory read does. The pass the loop runs inside
    persist must stay under the 0.2 s the issue sets -- the per-session scan
    took 2,000 x 1 ms here."""
    root = _projects(Path(os.environ["CLAUDE_CONFIG_DIR"]))
    manager = _manager(tmp_path, SESSIONS)
    _count_root_listings(monkeypatch, root, delay=0.001)

    started = time.perf_counter()
    manager.reconcile_models()
    elapsed = time.perf_counter() - started

    assert elapsed < 0.2, elapsed


def test_a_second_pass_within_the_window_reads_no_directory(
    home, tmp_path, monkeypatch
):
    root = _projects(Path(os.environ["CLAUDE_CONFIG_DIR"]))
    manager = _manager(tmp_path, 50)
    manager.reconcile_models()
    listings = _count_root_listings(monkeypatch, root)

    manager.reconcile_models()

    assert listings == []


# --------------------------------------------------------------------------
# the index answers what the full scan answers
# --------------------------------------------------------------------------

CID = "cafe0000-0000-0000-0000-000000000001"
#: max_age small enough that every call revalidates -- these cases are about
#: the incremental re-read seeing each change, not about the window.
FRESH = 1e-9


def _write(path: Path, text: str = "{}\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _both(cfg: Path, cid: str = CID):
    return (
        transcripts.find(cfg, cid),
        transcripts.find(cfg, cid, max_age=FRESH),
    )


def test_a_new_file_in_a_listed_directory_is_seen(tmp_path):
    cfg = tmp_path / "cfg"
    _projects(cfg, dirs=3)
    assert _both(cfg) == (None, None)

    made = _write(cfg / "projects" / "-elsewhere-1" / f"{CID}.jsonl")

    assert _both(cfg) == (made, made)


def test_a_new_project_directory_is_seen(tmp_path):
    cfg = tmp_path / "cfg"
    _projects(cfg, dirs=3)
    assert _both(cfg) == (None, None)

    made = _write(cfg / "projects" / "-brand-new" / f"{CID}.jsonl")

    assert _both(cfg) == (made, made)


def test_a_deleted_file_is_gone(tmp_path):
    cfg = tmp_path / "cfg"
    _projects(cfg, dirs=3)
    made = _write(cfg / "projects" / "-elsewhere-2" / f"{CID}.jsonl")
    assert _both(cfg) == (made, made)

    made.unlink()

    assert _both(cfg) == (None, None)


def test_the_same_name_in_two_directories_picks_what_the_scan_picks(tmp_path):
    cfg = tmp_path / "cfg"
    _projects(cfg, dirs=3)
    _write(cfg / "projects" / "-elsewhere-0" / f"{CID}.jsonl")
    _write(cfg / "projects" / "-elsewhere-2" / f"{CID}.jsonl")

    scan, indexed = _both(cfg)

    assert scan is not None and indexed == scan


def test_an_empty_file_is_not_a_match_and_a_written_one_beside_it_is(tmp_path):
    cfg = tmp_path / "cfg"
    _projects(cfg, dirs=3)
    _write(cfg / "projects" / "-elsewhere-0" / f"{CID}.jsonl", "")
    assert _both(cfg) == (None, None)

    written = _write(cfg / "projects" / "-elsewhere-1" / f"{CID}.jsonl")

    assert _both(cfg) == (written, written)


def test_a_file_that_gains_its_first_bytes_is_found_without_a_new_listing(tmp_path):
    """Writing into an existing file does not move its directory's mtime; the
    index holds the name and the byte count is asked at lookup."""
    cfg = tmp_path / "cfg"
    _projects(cfg, dirs=2)
    path = _write(cfg / "projects" / "-elsewhere-0" / f"{CID}.jsonl", "")
    assert transcripts.find(cfg, CID, max_age=60) is None

    path.write_text("{}\n", encoding="utf-8")

    assert transcripts.find(cfg, CID, max_age=60) == path


def test_each_config_dir_has_its_own_index(tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    _projects(one, dirs=1)
    _projects(two, dirs=1)
    made = _write(one / "projects" / "-elsewhere-0" / f"{CID}.jsonl")

    assert transcripts.find(one, CID, max_age=60) == made
    assert transcripts.find(two, CID, max_age=60) is None


def test_a_config_dir_without_projects_answers_none(tmp_path):
    assert transcripts.find(tmp_path / "nothing", CID, max_age=60) is None


def _age(*paths: Path, seconds: float = 3600) -> None:
    """Move mtimes into the past, out of the window where a listing is not
    trusted (``transcripts._RACY_SECONDS``)."""
    then = time.time() - seconds
    for path in paths:
        os.utime(path, (then, then))


def test_an_unchanged_directory_is_not_listed_again(tmp_path, monkeypatch):
    """The increment: a revalidation stats every project dir and lists only
    those whose mtime moved."""
    cfg = tmp_path / "cfg"
    root = _projects(cfg, dirs=5)
    dirs = sorted(root.iterdir())
    _age(root, *dirs)
    assert transcripts.find(cfg, CID, max_age=FRESH) is None
    listed = []
    real = os.scandir
    monkeypatch.setattr(
        os, "scandir", lambda path=".": listed.append(os.fspath(path)) or real(path)
    )

    assert transcripts.find(cfg, CID, max_age=FRESH) is None
    assert listed == []

    made = _write(dirs[3] / f"{CID}.jsonl")

    assert transcripts.find(cfg, CID, max_age=FRESH) == made
    assert listed == [str(dirs[3])]


def test_a_directory_listed_in_its_own_mtime_tick_is_listed_again(tmp_path):
    """A file made right after the listing, inside the same mtime tick,
    leaves the mtime as it was; such a listing is not trusted."""
    cfg = tmp_path / "cfg"
    root = _projects(cfg, dirs=1)
    pdir = root / "-elsewhere-0"
    _age(root)
    assert transcripts.find(cfg, CID, max_age=FRESH) is None
    stamp = pdir.stat().st_mtime_ns

    made = _write(pdir / f"{CID}.jsonl")
    os.utime(pdir, ns=(stamp, stamp))

    assert transcripts.find(cfg, CID, max_age=FRESH) == made
