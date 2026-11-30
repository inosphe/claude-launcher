"""daemon/basetemp_reaper.py: an ended session's basetemps go, and leave a row.

claunch-4zc51.2. Every case runs against a tmp root and a tmp history file;
nothing here touches the real ``C:/t``.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher.daemon import basetemp_reaper as br


def _run_tree(root: Path, name: str, *, workers: int = 2, summary: dict | None = None) -> Path:
    path = root / name
    for i in range(workers):
        gw = path / f"popen-gw{i}" / "test_x0"
        gw.mkdir(parents=True)
        (gw / "out.txt").write_text("x" * 10, encoding="utf-8")
    path.mkdir(parents=True, exist_ok=True)
    if summary is not None:
        (path / br.RUN_SUMMARY).write_text(json.dumps(summary), encoding="utf-8")
    return path


def _reaper(
    tmp_path: Path,
    sessions: list,
    foreign: set = frozenset(),
    grants: set = frozenset(),
) -> br.BasetempReaper:
    return br.BasetempReaper(
        lambda: list(sessions),
        root=tmp_path / "t",
        history=tmp_path / "daemon" / br.HISTORY_NAME,
        background=False,
        foreign=lambda: set(foreign),
        grants=lambda: set(grants),
    )


def _aged(path: Path, hours: float) -> Path:
    """Set ``path``'s mtime (and its entries') ``hours`` into the past."""
    when = time.time() - hours * 3600.0
    for root, dirs, names in os.walk(path):
        for name in [*dirs, *names]:
            os.utime(os.path.join(root, name), (when, when))
    os.utime(path, (when, when))
    return path


def _rows(tmp_path: Path) -> list:
    text = (tmp_path / "daemon" / br.HISTORY_NAME).read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line]


def _row_names(tmp_path: Path) -> set:
    """History path names, or an empty set while the file is being replaced."""
    try:
        return {Path(r["path"]).name for r in _rows(tmp_path)}
    except (OSError, ValueError):
        return set()


def _session(name: str) -> SimpleNamespace:
    return SimpleNamespace(sdef=SimpleNamespace(name=name))


def _age(path: Path, days: float) -> None:
    """Backdate a tree so the age gate treats it as abandoned."""
    stamp = time.time() - days * 86400.0
    for target in [path, *path.iterdir()]:
        try:
            os.utime(target, (stamp, stamp))
        except OSError:
            pass


# ---- naming ---------------------------------------------------------------- #

@pytest.mark.parametrize("name, session, expected", [
    ("s995c1011010955", "s995", True),
    ("s995w", "s995", True),
    ("s995w2", "s995", True),           # a numbered sweep generation
    ("s995-iso", "s995", True),
    ("s995", "s995", True),             # the bare name: the general test directory
    ("s995-", "s995", False),
    ("s995c101101095", "s995", False),  # nine digits: not changed_tests' stamp
    ("s995ww", "s995", False),
    ("s995c1011010955", "s99", False),  # s99 is a prefix of s995, not its owner
    ("s99c1011010955", "s995", False),
])
def test_matches_only_the_shapes(name, session, expected):
    assert br.matches(name, session) is expected


@pytest.mark.parametrize("name, session, expected", [
    ("s995w", "s995", True),
    ("s995w2", "s995", True),
    # A sweep run from a differently-named worktree: sweep.py names the
    # basetemp after $CLAUNCH_SESSION, which is that worktree's session.
    ("s995-07cd9bfd7e2cbe0dfc551b74w", "s995", True),
    ("s995-07cd9bfd7e2cbe0dfc551b74w3", "s995", True),
    ("s995-egr6yt1014051949", "s995", True),   # the stamped form
    ("s995-iso", "s995", False),        # a basetemp pinned by hand
    ("s995-ctrlj-treeiso", "s995", False),
    ("s995", "s995", False),            # the general test directory
    ("s995-", "s995", False),
    ("s995ww", "s995", False),
    ("s99-07cd9bfd7e2cbe0dfc551b74w", "s995", False),
])
def test_sweep_generation_is_the_swept_shapes_only(name, session, expected):
    assert br.sweep_generation(name, session) is expected


def test_is_sweep_tree_wants_the_xdist_workers(tmp_path):
    # The name is only the gate: a hand-pinned basetemp can end in "w" and a
    # serial run leaves no popen-gw*, so the content has to decide
    # (claunch-9gpqk: s677-narrow, s90-ipo2q-preview are not sweeps).
    xdist = _run_tree(tmp_path / "t", "s1w", workers=2)
    serial = _run_tree(tmp_path / "t", "s1-notasweepw", workers=0)
    assert br.is_sweep_tree(xdist) is True
    assert br.is_sweep_tree(serial) is False
    assert br.is_sweep_tree(tmp_path / "missing") is False


def test_owner_is_the_longest_matching_name():
    names = ["s995", "s995-rev2", "s99"]
    assert br.owner("s995-rev2c1011010955", names) == "s995-rev2"
    assert br.owner("s995-iso", names) == "s995"
    assert br.owner("s995c1011010955", names) == "s995"
    assert br.owner("s99w", names) == "s99"
    assert br.owner("s995", names) == "s995"
    assert br.owner("unrelated", names) is None
    assert br.owner("s995-rev2c1011010955", set(names)) == "s995-rev2"


def test_owner_by_prefix_lookup_agrees_with_scanning_every_session():
    # claunch-2r7vj replaced the scan over every session with a lookup of the
    # name's prefixes; the answer has to be the one the scan gave.
    def scanned(name, sessions):
        best = None
        for session in sessions:
            if br.matches(name, session) and (best is None or len(session) > len(best)):
                best = session
        return best

    sessions = ["s9", "s99", "s995", "s995-rev2", "s29", "s29-egr6y", "sweep", ""]
    dirs = [
        "s995-rev2c1011010955", "s995-iso", "s99w", "s99w15", "s9-x", "s9",
        "s29-07cd9bfd7e2cbe0dfc551b74w", "s29-egr6yt1014051949", "s29w",
        "s995x", "s9950", "sweepw", "dfv2-a", "s1162tree3", "", "s",
    ]
    for name in dirs:
        assert br.owner(name, sessions) == scanned(name, sessions), name
        assert br.owner(name, set(sessions)) == scanned(name, sessions), name


# ---- the exit hook ---------------------------------------------------------- #

def test_exit_removes_the_sessions_basetemps_and_leaves_a_row(tmp_path):
    root = tmp_path / "t"
    summary = {"tree": "abc123", "exit_code": 0, "counts": {"passed": 3}, "workers": 2}
    _run_tree(root, "s995c1011010955", workers=2, summary=summary)
    _run_tree(root, "s995w", workers=4)
    _run_tree(root, "s995-iso", workers=0)

    _reaper(tmp_path, [("s995", True)]).session_exited(_session("s995"))

    assert list(root.iterdir()) == []
    rows = {Path(r["path"]).name: r for r in _rows(tmp_path)}
    assert set(rows) == {"s995c1011010955", "s995w", "s995-iso"}
    row = rows["s995c1011010955"]
    assert row["session"] == "s995"
    assert row["outcome"] == "removed"
    assert row["workers"] == 2
    assert row["files"] == 3
    assert row["run"] == summary
    assert "started_at" in row and "ended_at" in row and "reaped_at" in row
    assert rows["s995w"]["workers"] == 4


def test_exit_removes_the_general_test_directory_too(tmp_path):
    """``<root>/<session>`` ($CLAUNCH_TEST_DIR) is reaped with the basetemps.

    That is the kill/archive cleanup: whatever a session wrote there
    (browser profiles, playwright reports) goes when the session ends,
    without the session remembering to clean it.
    """
    root = tmp_path / "t"
    general = root / "s995"
    (general / "browser-profile").mkdir(parents=True)
    (general / "browser-profile" / "prefs.js").write_text("x", encoding="utf-8")
    keep = _run_tree(root, "s995c1011010955")

    _reaper(tmp_path, [("s995", True)]).session_exited(_session("s995"))

    assert not general.exists()
    assert not keep.exists()
    names = {Path(r["path"]).name for r in _rows(tmp_path)}
    assert names == {"s995", "s995c1011010955"}


def test_exit_leaves_other_sessions_with_nested_names_alone(tmp_path):
    root = tmp_path / "t"
    _run_tree(root, "s995c1011010955")
    keep = [
        _run_tree(root, "s99c1011010955"),        # shorter name, different session
        _run_tree(root, "s9951c1011010955"),      # longer name, different session
        _run_tree(root, "s995-rev2c1011010955"),  # a live session named s995-rev2
        _run_tree(root, "s995-rev2w"),
    ]
    sessions = [("s995", True), ("s99", False), ("s9951", False), ("s995-rev2", False)]

    _reaper(tmp_path, sessions).session_exited(_session("s995"))

    assert sorted(root.iterdir()) == sorted(keep)
    assert [Path(r["path"]).name for r in _rows(tmp_path)] == ["s995c1011010955"]


def test_files_outside_the_root_are_never_touched(tmp_path):
    # sweep.py's "<session>w" can coincide with a leader's sweep worktree
    # name (claunch-sweep-basetemp-collision-77x); only the root is looked at.
    elsewhere = tmp_path / "worktrees" / "s995w"
    elsewhere.mkdir(parents=True)
    (tmp_path / "t").mkdir()

    _reaper(tmp_path, [("s995", True)]).session_exited(_session("s995"))

    assert elsewhere.is_dir()


def _graves(root: Path) -> list:
    return sorted(p for p in root.iterdir() if p.name.startswith(br.TOMBSTONE))


def test_a_directory_that_cannot_be_removed_is_skipped_and_recorded(tmp_path, monkeypatch):
    root = tmp_path / "t"
    locked = _run_tree(root, "s995c1011010955")
    _run_tree(root, "s995c1011020000")
    real_unlink = br._unlink

    def unlink(path):
        # A file another process holds open (Windows): refused every time.
        if "s995c1011010955" in path and path.endswith("out.txt") and "popen-gw0" in path:
            raise PermissionError(path)
        real_unlink(path)

    monkeypatch.setattr(br, "_unlink", unlink)
    _reaper(tmp_path, [("s995", True)]).session_exited(_session("s995"))

    rows = {Path(r["path"]).name: r for r in _rows(tmp_path)}
    assert rows["s995c1011010955"]["outcome"] == "locked"
    assert rows["s995c1011010955"]["locked"]
    assert rows["s995c1011020000"]["outcome"] == "removed"
    # What stayed is under the tombstone name, for the next boot to finish.
    assert not locked.exists()
    [grave] = _graves(root)
    assert grave.name.endswith("-s995c1011010955")
    # The retry added the write bit; it must not have taken read and search
    # away -- a 0200 directory is one no later walk can list (claunch-ersj2).
    mode = (grave / "popen-gw0" / "test_x0").stat().st_mode
    assert mode & stat.S_IRUSR and mode & stat.S_IXUSR and mode & stat.S_IWUSR
    shutil.rmtree(root)


def test_read_only_files_are_removed(tmp_path):
    # git writes .git/objects read-only; Windows' os.unlink refuses those
    # until the bit is cleared (claunch-4zc51.3: 1129 such files kept two
    # deployed-daemon basetemps "locked" on every pass).
    root = tmp_path / "t"
    tree = _run_tree(root, "s995c1011010955")
    obj = tree / "popen-gw0" / "test_x0" / "repo" / ".git" / "objects" / "03"
    obj.mkdir(parents=True)
    for name in ("e0bec8", "1d0413"):
        (obj / name).write_bytes(b"blob")
        os.chmod(obj / name, stat.S_IREAD)

    _reaper(tmp_path, [("s995", True)]).session_exited(_session("s995"))

    assert not tree.exists()
    [row] = _rows(tmp_path)
    assert row["outcome"] == "removed"
    assert "locked" not in row


def test_an_unlistable_0200_tree_is_repaired_and_removed(tmp_path):
    # claunch-zbu54: a basetemp written before the claunch-ersj2 fix is 0200,
    # so rmtree fails on os.scandir before removing anything. The removal
    # retry never reached it: 9,135 of 10,033 history rows on 2026-10-22 were
    # "locked", the same trees over and over, and their inodes were never
    # freed. The walk needs read and search back, not the write bit.
    root = tmp_path / "t"
    tree = _run_tree(root, "s995c1011010955")
    for path in (tree / "popen-gw0", tree):
        os.chmod(path, 0o200)

    _reaper(tmp_path, [("s995", True)]).session_exited(_session("s995"))

    assert not tree.exists()
    [row] = _rows(tmp_path)
    assert row["outcome"] == "removed"
    assert "locked" not in row


def test_a_listing_that_keeps_failing_is_recorded_not_retried_forever(tmp_path, monkeypatch):
    # A directory that cannot be listed even after its read and search bits
    # are back is recorded once as locked; the erase goes on with the rest.
    root = tmp_path / "t"
    _run_tree(root, "s995c1011010955")
    real_scan = br._scan
    refused = []

    def scan(path):
        if path.endswith("popen-gw0"):
            refused.append(path)
            raise PermissionError(path)
        return real_scan(path)

    monkeypatch.setattr(br, "_scan", scan)
    _reaper(tmp_path, [("s995", True)]).session_exited(_session("s995"))

    [row] = _rows(tmp_path)
    assert row["outcome"] == "locked"
    assert [Path(p).name for p in row["locked"]] == ["popen-gw0"]
    assert len(refused) == 2              # the first try and one after chmod
    [grave] = _graves(root)
    assert (grave / "popen-gw0").is_dir()
    assert not (grave / "popen-gw1").exists()


# ---- the boot pass ---------------------------------------------------------- #

def test_boot_reaps_ended_sessions_and_spares_running_ones(tmp_path):
    root = tmp_path / "t"
    _run_tree(root, "s1c1011010955")
    alive = _run_tree(root, "s2c1011010955")
    sessions = [("s1", True), ("s2", False)]

    _reaper(tmp_path, sessions).reap_ended()

    assert list(root.iterdir()) == [alive]
    assert [r["session"] for r in _rows(tmp_path)] == ["s1"]


def test_boot_lists_the_root_once_for_every_ended_session(tmp_path, monkeypatch):
    # claunch-2r7vj: a listing per ended session made the boot pass
    # (names x entries x sessions); one listing serves them all.
    root = tmp_path / "t"
    for name in ("s1", "s2", "s3", "s30"):
        _run_tree(root, f"{name}c1011010955")
    alive = _run_tree(root, "s4c1011010955")
    sessions = [("s1", True), ("s2", True), ("s3", True), ("s30", True), ("s4", False)]
    listed = []
    real = Path.iterdir

    def counting(self):
        if self == root:
            listed.append(self)
        return real(self)

    monkeypatch.setattr(Path, "iterdir", counting)
    _reaper(tmp_path, sessions).reap_ended()

    assert len(listed) == 1
    assert list(root.iterdir()) == [alive]
    by_session = {r["session"]: Path(r["path"]).name for r in _rows(tmp_path)}
    assert by_session == {
        "s1": "s1c1011010955", "s2": "s2c1011010955",
        "s3": "s3c1011010955", "s30": "s30c1011010955",
    }


def test_registry_view_treats_held_and_os_ended_sessions_as_running():
    def rec(name, exited, **extra):
        return SimpleNamespace(sdef=SimpleNamespace(name=name), exited=exited, **extra)

    manager = SimpleNamespace(list=lambda: [
        rec("gone", True),
        rec("live", False),
        rec("held", True, held_at="2026-10-11T00:00:00+00:00"),
        rec("oslogoff", True, ended_by_os=True),
    ])
    assert br.registry_view(manager)() == [
        ("gone", True), ("live", False), ("held", False), ("oslogoff", False),
    ]


def test_a_daemon_shutdown_runs_no_exit_hooks(tmp_path):
    # The manager's guard is what keeps a restart from deleting anything:
    # shutting_down short-circuits the funnel the reaper hangs off.
    from claude_launcher.daemon.manager import SessionManager

    called = []
    fake = SimpleNamespace(shutting_down=True, exit_hooks=[called.append])
    SessionManager._session_exited(fake, _session("s995"))
    assert called == []


# ---- the periodic pass (claunch-ssroc) --------------------------------------- #
# Boot and the exit funnel only see a session end, so a leader that sweeps
# between handoffs used to keep every generation until the next handoff.

def test_the_periodic_pass_keeps_the_newest_generation_and_ages_out_the_rest(tmp_path):
    root = tmp_path / "t"
    newest = _aged(_run_tree(root, "s29w"), 0)
    old = _aged(_run_tree(root, "s29w5"), 7)
    old2 = _aged(_run_tree(root, "s29w4"), 9)
    fresh = _aged(_run_tree(root, "s29w2"), 1)     # not oldest, but still young

    rows = _reaper(tmp_path, [("s29", False)]).reap_live()

    assert newest.is_dir()
    assert fresh.is_dir()
    assert not old.exists() and not old2.exists()
    assert {Path(r["path"]).name for r in rows} == {"s29w5", "s29w4"}
    assert {r["reason"] for r in rows} == {"sweep-generation"}
    assert {r["session"] for r in rows} == {"s29"}
    assert {r["outcome"] for r in rows} == {"removed"}
    assert {Path(r["path"]).name for r in _rows(tmp_path)} == {"s29w5", "s29w4"}


def test_the_periodic_pass_reaps_a_worktree_sweeps_generartions(tmp_path):
    # claunch-9gpqk: sweep.py names the basetemp after $CLAUNCH_SESSION, and
    # a leader's sweep runs from a differently-named worktree, so the tree is
    # "<session>-<label>w". Once that worktree session is gone from the
    # registry, owner() collapses the name to the leader -- alive, so neither
    # the generation branch nor the orphan branch used to reach it (339 such
    # trees under s29 on 2026-10-22).
    root = tmp_path / "t"
    newest = _aged(_run_tree(root, "s29-ca5e348ea55ca759c74e5529w"), 0)
    old = _aged(_run_tree(root, "s29-0127c4f7c5d6cbd8e1cc25b0w"), 24 * 9)
    old2 = _aged(_run_tree(root, "s29-07cd9bfd7e2cbe0dfc551b74w"), 24 * 7)
    young = _aged(_run_tree(root, "s29-ff00ff00ff00ff00ff00ff00w"), 2)
    stamped = _aged(_run_tree(root, "s29-egr6yt1014051949"), 24 * 8)
    # Name says sweep, content says a hand-pinned serial basetemp: kept.
    serial_w = _aged(_run_tree(root, "s29-ipo2q-previeww", workers=0), 24 * 9)
    # Not a sweep shape at all: kept.
    pinned = _aged(_run_tree(root, "s29-ctrlj-treeiso"), 24 * 9)

    rows = _reaper(tmp_path, [("s29", False)]).reap_live()

    assert newest.is_dir()
    assert young.is_dir()
    assert serial_w.is_dir()
    assert pinned.is_dir()                # a basetemp pinned by hand
    assert not old.exists() and not old2.exists() and not stamped.exists()
    assert {Path(r["path"]).name for r in rows} == {
        "s29-0127c4f7c5d6cbd8e1cc25b0w", "s29-07cd9bfd7e2cbe0dfc551b74w",
        "s29-egr6yt1014051949"}


def test_the_periodic_pass_keeps_a_generation_a_live_grant_is_using(tmp_path):
    # The session holds the measurement window: its run is writing into
    # <session>w right now, so no generation of it goes.
    root = tmp_path / "t"
    held = _aged(_run_tree(root, "s29w"), 9)
    other = _aged(_run_tree(root, "s29w4"), 9)

    rows = _reaper(tmp_path, [("s29", False)], grants={"s29"}).reap_live()

    assert held.is_dir() and other.is_dir()
    assert rows == []


def test_the_periodic_pass_leaves_ended_foreign_and_other_names_alone(tmp_path):
    root = tmp_path / "t"
    ended = _aged(_run_tree(root, "s1w"), 9)
    foreign = _aged(_run_tree(root, "s2w"), 9)
    nested = _aged(_run_tree(root, "s995-rev2w"), 9)
    mine = _aged(_run_tree(root, "s3w9"), 9)
    keep_newest = _aged(_run_tree(root, "s3w"), 0)
    sessions = [("s1", True), ("s2", False), ("s995", False),
                ("s995-rev2", False), ("s3", False)]

    alien = _aged(_run_tree(root, "s7w"), 24 * 9)   # only s7 (elsewhere) knows it

    rows = _reaper(tmp_path, sessions, foreign={"s2", "s7"}).reap_live()

    assert ended.is_dir()                 # the exit funnel's business
    assert foreign.is_dir()               # live under another instance
    assert alien.is_dir()                 # orphan-shaped, but a foreign live name
    assert nested.is_dir()                # another live session's
    assert keep_newest.is_dir()
    assert not mine.exists()
    assert [Path(r["path"]).name for r in rows] == ["s3w9"]


def test_the_periodic_pass_reaps_only_old_orphan_names(tmp_path):
    root = tmp_path / "t"
    stale = _aged(_run_tree(root, "sweepw"), 24 * 8)
    young = _aged(_run_tree(root, "dfv2-abc"), 24 * 3)
    owned = _aged(_run_tree(root, "s1c1011010955"), 24 * 8)

    rows = _reaper(tmp_path, [("s1", False)]).reap_live()

    assert not stale.exists()
    assert young.is_dir()                 # younger than basetemp_orphan_days
    assert owned.is_dir()                 # a known name, still running
    assert [(Path(r["path"]).name, r["orphan"]) for r in rows] == [("sweepw", True)]
    assert rows[0]["session"] is None


def test_the_periodic_pass_reads_its_thresholds_from_the_config(tmp_path):
    from claude_launcher import store

    root = tmp_path / "t"
    young = _aged(_run_tree(root, "s1w"), 3)
    _aged(_run_tree(root, "s1w2"), 4)
    store.set_daemon_field("basetemp_sweep_hours", 0)
    store.set_daemon_field("basetemp_orphan_days", 0)

    rows = _reaper(tmp_path, [("s1", False)]).reap_live()

    assert young.is_dir()
    assert rows == []
    assert br.settings() == (0.0, 0.0)


def test_the_clock_runs_the_pass_off_the_event_loop_and_stops(tmp_path):
    root = tmp_path / "t"
    old = _aged(_run_tree(root, "s1w2"), 9)
    _aged(_run_tree(root, "s1w"), 0)
    reaper = _reaper(tmp_path, [("s1", False)])

    async def scenario():
        clock = br.BasetempClock(reaper, poll=0.01)
        clock.start()
        for _ in range(100):
            await asyncio.sleep(0.01)
            if clock.last is not None:
                break
        await clock.shutdown()
        return clock.last

    rows = asyncio.run(scenario())

    assert not old.exists()
    assert [Path(r["path"]).name for r in rows] == ["s1w2"]
# ---- abandoned trees: who they belong to --------------------------------- #
# A tree whose session is in no registry has only its name (claunch-2hnyf):
# the prefix before the stamp, the trailing w or the first dash.

@pytest.mark.parametrize("name, expected", [
    ("s995c1011010955", "s995"),
    ("s995w", "s995"),
    ("s995-iso", "s995"),
    ("s995-rev2w", "s995-rev2"),
    ("s995-rev2c1011010955", "s995-rev2"),
    ("s995-", None),
    ("unrelated", None),
    ("pytest-of-user", "pytest"),
])
def test_derived_owner_is_the_longest_session_shaped_prefix(name, expected):
    assert br.derived_owner(name) == expected


@pytest.mark.parametrize("name, expected", [
    ("s995", True),
    ("s995-rev2", True),
    ("s995c1011010955", False),   # a basetemp name, not a session name
    ("pytest", False),
    ("worker-3", False),
])
def test_looks_like_session_accepts_the_loops_names_only(name, expected):
    assert br.looks_like_session(name) is expected


def test_candidates_take_ended_and_abandoned_trees_and_keep_live_ones(tmp_path):
    root = tmp_path / "t"
    ended = _run_tree(root, "s1c1011010955")
    alive = _run_tree(root, "s2c1011010955")
    held_alive = _run_tree(root, "s3c1011010955")
    abandoned = _run_tree(root, "s42c1011010955")
    reused_name = _run_tree(root, "s43-rev2c1011010955")
    for path in (ended, alive, held_alive, abandoned, reused_name):
        _age(path, 5)
    fresh = _run_tree(root, "s45c1011010955")
    not_a_session = _run_tree(root, "logs-2026")
    _age(not_a_session, 5)
    sessions = [("s1", True), ("s2", False), ("s3", False)]

    picked = _reaper(tmp_path, sessions).candidates()

    assert sorted(path.name for _session_name, path in picked) == [
        "s1c1011010955", "s42c1011010955", "s43-rev2c1011010955",
    ]
    owners = {path.name: name for name, path in picked}
    assert owners["s42c1011010955"] == "s42"
    assert owners["s43-rev2c1011010955"] == "s43-rev2"
    assert fresh.is_dir()


def test_candidates_use_the_longest_known_owner(tmp_path):
    # s99 is live and s995 ended; s995's tree is not s99's to keep.
    root = tmp_path / "t"
    theirs = _run_tree(root, "s99c1011010955")
    theirs2 = _run_tree(root, "s995c1011010955")
    _age(theirs, 5)
    _age(theirs2, 5)

    picked = _reaper(tmp_path, [("s99", False), ("s995", True)]).candidates()

    assert [path.name for _name, path in picked] == ["s995c1011010955"]


def test_candidates_spare_a_name_live_in_another_instance(tmp_path):
    root = tmp_path / "t"
    theirs = _run_tree(root, "s42c1011010955")
    _age(theirs, 5)

    picked = _reaper(tmp_path, [], foreign={"s42"}).candidates()

    assert picked == []


def test_prune_dry_run_deletes_nothing_and_writes_no_history(tmp_path):
    root = tmp_path / "t"
    ended = _run_tree(root, "s1c1011010955")
    abandoned = _run_tree(root, "s42c1011010955")
    _age(ended, 5)
    _age(abandoned, 5)

    rows = _reaper(tmp_path, [("s1", True)]).prune()

    assert ended.is_dir() and abandoned.is_dir()
    assert not (tmp_path / "daemon" / br.HISTORY_NAME).exists()
    assert {row["outcome"] for row in rows} == {"dry-run"}
    assert {row["session"] for row in rows} == {"s1", "s42"}


def test_prune_apply_renames_the_tree_before_deleting_anything(tmp_path, monkeypatch):
    root = tmp_path / "t"
    tree = _run_tree(root, "s1c1011010955")
    _age(tree, 5)
    real_unlink = br._unlink
    seen = []

    def unlink(path):
        seen.append((path, tree.exists()))
        real_unlink(path)

    monkeypatch.setattr(br, "_unlink", unlink)
    _reaper(tmp_path, [("s1", True)]).prune(apply=True)

    assert seen
    assert all(Path(p).relative_to(root).parts[0].startswith(br.TOMBSTONE) for p, _ in seen)
    assert not any(still for _p, still in seen), "a file went while the tree had its name"
    assert list(root.iterdir()) == []
    [row] = _rows(tmp_path)
    assert row["session"] == "s1"
    assert row["outcome"] == "removed"
    assert row["path"] == tree.as_posix()
    assert row["reap_id"]


def test_prune_apply_records_a_locked_tree_once(tmp_path, monkeypatch):
    root = tmp_path / "t"
    locked = _run_tree(root, "s1c1011010955")
    _age(locked, 5)
    real_unlink = br._unlink

    def unlink(path):
        if "popen-gw0" in path:
            raise PermissionError(path)
        real_unlink(path)

    monkeypatch.setattr(br, "_unlink", unlink)
    _reaper(tmp_path, [("s1", True)]).prune(apply=True)

    assert [row["outcome"] for row in _rows(tmp_path)] == ["locked"]
    assert len(_graves(root)) == 1


# ---- the boot sweep of abandoned trees ----------------------------------- #

def test_boot_sweep_takes_only_old_abandoned_session_trees(tmp_path):
    root = tmp_path / "t"
    abandoned = _run_tree(root, "s42c1011010955")
    fresh = _run_tree(root, "s43c1011010955")
    not_a_session = _run_tree(root, "notes-2026")
    alive = _run_tree(root, "s1c1011010955")
    for path in (abandoned, not_a_session, alive):
        _age(path, br.ORPHAN_AGE_DAYS + 2)

    _reaper(tmp_path, [("s1", False)]).reap_ended()

    assert not abandoned.exists()
    assert fresh.is_dir() and not_a_session.is_dir() and alive.is_dir()
    assert [(row["session"], row["outcome"]) for row in _rows(tmp_path)] == [
        ("s42", "removed")
    ]


def test_boot_sweep_keeps_a_held_sessions_trees(tmp_path):
    # registry_view reports a held session as not ended (Session.held_at),
    # which is the whole of the hold exemption here (claunch-2hnyf).
    root = tmp_path / "t"
    held = _run_tree(root, "s1c1011010955")
    _age(held, br.ORPHAN_AGE_DAYS + 2)

    _reaper(tmp_path, [("s1", False)]).reap_ended()

    assert held.is_dir()
    assert not (tmp_path / "daemon" / br.HISTORY_NAME).exists()


# ---- the history file -------------------------------------------------------- #

def test_history_drops_rows_past_retention(tmp_path):
    history = tmp_path / "daemon" / br.HISTORY_NAME
    history.parent.mkdir(parents=True)
    old = {"session": "s0", "path": "x", "reaped_at": "2000-01-01T00:00:00+00:00"}
    history.write_text(json.dumps(old) + "\n", encoding="utf-8")
    _run_tree(tmp_path / "t", "s1c1011010955")

    _reaper(tmp_path, [("s1", True)]).reap_ended()

    assert [r["session"] for r in _rows(tmp_path)] == ["s1"], (
        history.read_text(encoding="utf-8"), sorted(p.name for p in history.parent.iterdir()))


def test_history_write_survives_a_reader_holding_the_file(tmp_path):
    # A scanner or indexer holding the history file for a moment made
    # os.replace answer WinError 5 and the row was never written (claunch-xqk1w).
    history = tmp_path / "daemon" / br.HISTORY_NAME
    history.parent.mkdir(parents=True)
    history.write_text("", encoding="utf-8")
    _run_tree(tmp_path / "t", "s1c1011010955")

    def release_soon(handle):
        time.sleep(0.1)
        handle.close()

    with open(history, "rb") as handle:  # no FILE_SHARE_DELETE, as Python's open()
        threading.Thread(target=release_soon, args=(handle,)).start()
        _reaper(tmp_path, [("s1", True)]).reap_ended()

    assert [r["session"] for r in _rows(tmp_path)] == ["s1"]


def test_the_suite_never_reaps_the_real_root(tmp_path):
    # conftest points the default root into tmp_path: tests that boot the
    # real daemon (test_restart_gate, test_daemon_restart, ...) reach
    # reap_ended() over registries of made-up names.
    assert br.default_root() == tmp_path / ".basetemp-root"
    assert br.BasetempReaper(lambda: []).root == tmp_path / ".basetemp-root"


# ---- other daemon instances -------------------------------------------------- #
# Names are per instance; C:/t is per machine (s995-rev2, CHANGES REQUESTED @
# 7fadbd8c: local2 and migtest exist on this host and hand out their own sN).

def test_a_name_live_in_another_instance_is_kept(tmp_path):
    root = tmp_path / "t"
    theirs = _run_tree(root, "s1c1011010955")
    _run_tree(root, "s2c1011010955")
    sessions = [("s1", True), ("s2", True)]

    _reaper(tmp_path, sessions, foreign={"s1"}).reap_ended()

    assert list(root.iterdir()) == [theirs]
    assert [r["session"] for r in _rows(tmp_path)] == ["s2"]


def _record(name: str, **extra) -> dict:
    return {"def": {"name": name}, "was_running": False, **extra}


def test_foreign_live_reads_every_other_instances_registry(home, monkeypatch):
    import sqlite3

    # This daemon is the named instance "mine"; the default and "local2"
    # are the others. One keeps a sessions.db, the other only the legacy
    # sessions.json an older instance still has.
    monkeypatch.setenv("CLAUNCH_DAEMON", "mine")
    mine = home / "daemons" / "mine"
    mine.mkdir(parents=True)
    (mine / "sessions.json").write_text(
        json.dumps([_record("s9", was_running=True)]), encoding="utf-8")

    default = home / "daemon"
    default.mkdir()
    conn = sqlite3.connect(default / "sessions.db")
    conn.execute("CREATE TABLE sessions (name TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at TEXT)")
    for rec in (_record("s0", was_running=True), _record("s3"),
                _record("s4", held_at="2026-10-11T00:00:00+00:00")):
        conn.execute("INSERT INTO sessions (name, data) VALUES (?, ?)",
                     (rec["def"]["name"], json.dumps(rec)))
    conn.commit()
    conn.close()

    local2 = home / "daemons" / "local2"
    local2.mkdir(parents=True)
    (local2 / "sessions.json").write_text(
        json.dumps([_record("s1", was_running=True), _record("s2")]), encoding="utf-8")

    assert br.foreign_live() == {"s0", "s4", "s1"}


def test_foreign_live_survives_unreadable_registries(home, monkeypatch):
    monkeypatch.setenv("CLAUNCH_DAEMON", "mine")
    broken = home / "daemons" / "broken"
    broken.mkdir(parents=True)
    (broken / "sessions.json").write_text("{not json", encoding="utf-8")
    (home / "daemon").mkdir()
    (home / "daemon" / "sessions.db").write_bytes(b"not a database")

    assert br.foreign_live() == set()


# ---- load on the daemon (claunch-d18v8.4) ----------------------------------- #

def test_describe_counts_files_bytes_workers_and_times_in_one_walk(tmp_path):
    path = _run_tree(tmp_path / "t", "s1c0101000000", workers=3)
    for i, when in enumerate((1_000_000_000, 1_000_000_300, 1_000_000_600)):
        os.utime(path / f"popen-gw{i}" / "test_x0" / "out.txt", (when, when))
    row = br.describe(path)
    assert (row["workers"], row["files"], row["bytes"]) == (3, 3, 30)
    assert row["seconds"] == 600.0
    assert row["started_at"] < row["ended_at"]


def test_describe_of_an_empty_tree_falls_back_to_its_own_time(tmp_path):
    path = tmp_path / "t" / "s1c0101000001"
    path.mkdir(parents=True)
    row = br.describe(path)
    assert (row["workers"], row["files"], row["bytes"]) == (0, 0, 0)
    assert "started_at" in row


def test_boot_pass_waits_for_its_delay_and_reads_the_registry_then(tmp_path):
    root = tmp_path / "t"
    gone = _run_tree(root, "s7c0101000000")
    sessions: list = []
    reaper = br.BasetempReaper(
        lambda: list(sessions), root=root, history=tmp_path / "daemon" / br.HISTORY_NAME,
        background=False, foreign=lambda: set(), boot_delay=0.3,
    )
    reaper.reap_ended()
    assert gone.exists(), "the boot pass ran before its delay"
    sessions.append(("s7", True))   # ended while the pass was waiting
    deadline = time.time() + 10
    while gone.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert not gone.exists()


def test_a_run_rests_between_trees(tmp_path, monkeypatch):
    root = tmp_path / "t"
    _run_tree(root, "s8c0101000000")
    _run_tree(root, "s8c0101000001")
    rests: list = []
    monkeypatch.setattr(br.time, "sleep", lambda seconds: rests.append(seconds))
    reaper = br.BasetempReaper(
        lambda: [("s8", True)], root=root, history=tmp_path / "daemon" / br.HISTORY_NAME,
        background=False, foreign=lambda: set(), pause=0.7,
    )
    assert len(reaper.reap(["s8"])) == 2
    assert rests == [0.7, 0.7]


# ---- the reaper's own thread (claunch-2ybw3.14) ------------------------------ #
#
# Exit passes ran on the shared background pool; each pass waits on the
# reaper's lock, so an exit burst parked every pool thread on that lock and
# the cflow2 clock stalled behind basetemp deletion. The daemon now queues
# them for one thread of the reaper's own.

def _threaded(tmp_path: Path, sessions: list) -> br.BasetempReaper:
    return br.BasetempReaper(
        lambda: list(sessions),
        root=tmp_path / "t",
        history=tmp_path / "daemon" / br.HISTORY_NAME,
        background=True,
        foreign=lambda: set(),
        grants=lambda: set(),
        boot_delay=0.0,
        pause=0.0,
        step_pause=0.0,
        live_window=0.0,
    )


def _no_pool(monkeypatch) -> None:
    from claude_launcher.daemon import pools

    def refuse(*_a, **_k):
        raise AssertionError("the reaper used the shared background pool")

    monkeypatch.setattr(pools, "submit_background", refuse)


def _until(check, seconds: float = 10.0) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return check()


def _pool_threads() -> set:
    return {t.name for t in threading.enumerate() if t.name.startswith("background")}


def test_exits_queue_while_a_pass_holds_the_lock_and_use_no_pool_thread(tmp_path, monkeypatch):
    _no_pool(monkeypatch)
    root = tmp_path / "t"
    names = ["s901", "s902", "s903"]
    trees = [_run_tree(root, f"{n}c0101000000") for n in names]
    reaper = _threaded(tmp_path, [(n, True) for n in names])
    before = _pool_threads()

    with reaper._lock:            # a pass that is still deleting
        async def on_loop() -> float:
            start = time.monotonic()
            for n in names:
                reaper.session_exited(_session(n))
            return time.monotonic() - start

        took = asyncio.run(on_loop())
        assert took < 0.5, f"session_exited waited {took:.2f}s on the event loop"
        time.sleep(0.2)
        assert all(t.exists() for t in trees), "a pass ran without the lock"
        assert _pool_threads() <= before
        assert reaper._worker is not None and reaper._worker.name == "basetemp-reaper"

    assert _until(lambda: not any(t.exists() for t in trees))
    # reap() appends a batch's rows after its last rmtree (basetemp_reaper.
    # reap), so the trees are gone a moment before the history says so.
    want = {t.name for t in trees}
    assert _until(lambda: _row_names(tmp_path) == want), _row_names(tmp_path)


def test_queued_exits_fold_into_one_pass_and_passes_never_overlap(tmp_path, monkeypatch):
    _no_pool(monkeypatch)
    root = tmp_path / "t"
    for n in ("s911", "s912", "s913"):
        _run_tree(root, f"{n}c0101000000")
    reaper = _threaded(tmp_path, [(n, True) for n in ("s911", "s912", "s913")])
    real = reaper.reap
    calls: list = []
    active = [0, 0]               # now, most
    entered = threading.Event()

    def reap(names):
        calls.append(list(names))
        active[0] += 1
        active[1] = max(active[1], active[0])
        entered.set()
        try:
            return real(names)
        finally:
            active[0] -= 1

    monkeypatch.setattr(reaper, "reap", reap)
    with reaper._lock:
        reaper.session_exited(_session("s911"))
        assert entered.wait(5), "the first pass never started"
        reaper.session_exited(_session("s912"))
        reaper.session_exited(_session("s913"))
        reaper.session_exited(_session("s912"))   # a repeat is one name
    assert _until(lambda: len(calls) == 2 and active[0] == 0)
    assert calls == [["s911"], ["s912", "s913"]]
    assert active[1] == 1
    assert list(root.iterdir()) == []


def test_the_reaper_thread_outlives_a_failing_pass(tmp_path, monkeypatch):
    _no_pool(monkeypatch)
    root = tmp_path / "t"
    keep = _run_tree(root, "s921c0101000000")
    gone = _run_tree(root, "s922c0101000000")
    reaper = _threaded(tmp_path, [("s921", True), ("s922", True)])
    real = reaper.reap
    failed = threading.Event()

    def reap(names):
        if "s921" in names:
            failed.set()
            raise RuntimeError("boom")
        return real(names)

    monkeypatch.setattr(reaper, "reap", reap)
    reaper.session_exited(_session("s921"))
    assert failed.wait(5)
    reaper.session_exited(_session("s922"))
    assert _until(lambda: not gone.exists())
    assert keep.exists()


def test_boot_requests_run_on_the_reaper_thread_too(tmp_path, monkeypatch):
    _no_pool(monkeypatch)
    root = tmp_path / "t"
    gone = _run_tree(root, "s931c0101000000")
    reaper = _threaded(tmp_path, [("s931", True)])
    seen: list = []
    real = reaper.reap_boot

    def reap_boot(names):
        seen.append(threading.current_thread().name)
        return real(names)

    monkeypatch.setattr(reaper, "reap_boot", reap_boot)
    reaper.reap_ended()
    assert _until(lambda: not gone.exists())
    assert seen == ["basetemp-reaper"]


def test_an_exit_dropped_from_the_queue_at_daemon_exit_is_reaped_by_the_next_boot(tmp_path, monkeypatch):
    """The reaper thread is a daemon thread: requests still queued when the
    daemon exits are dropped. The next boot's reap_ended lists every ended
    session, so it deletes what the dropped request would have."""
    _no_pool(monkeypatch)
    root = tmp_path / "t"
    tree = _run_tree(root, "s941c0101000000")
    sessions = [("s941", True)]
    first = _threaded(tmp_path, sessions)
    first._lock.acquire()         # the daemon exits before the pass runs
    try:
        first.session_exited(_session("s941"))
        time.sleep(0.1)
        assert tree.exists()
        nxt = br.BasetempReaper(
            lambda: list(sessions), root=root,
            history=tmp_path / "daemon" / br.HISTORY_NAME,
            background=False, foreign=lambda: set(), grants=lambda: set(),
        )
        nxt.reap_ended()
        assert not tree.exists()
    finally:
        first._lock.release()


# ---- one walk, paced, resumable (claunch-k2u7a) ---------------------- #
#
# A restart spent minutes of one core describing every tree and then removing
# it in a second uninterrupted walk (th-720e46, 2026-11-30). The erase now
# counts as it deletes, rests every few entries, renames first so a restart
# leaves a tombstone the next boot finishes, and judges each tree again right
# before it goes.

class _Crash(BaseException):
    """A daemon killed mid-erase: nothing after the raise runs."""


def test_the_erase_rests_every_step_and_counts_in_the_same_walk(tmp_path, monkeypatch):
    root = tmp_path / "t"
    tree = _run_tree(root, "s8c0101000000", workers=3)
    events: list = []
    real_unlink, real_scan = br._unlink, br._scan

    def unlink(path):
        events.append("rm")
        real_unlink(path)

    scans: list = []

    def scan(path):
        scans.append(path)
        return real_scan(path)

    monkeypatch.setattr(br, "_unlink", unlink)
    monkeypatch.setattr(br, "_scan", scan)
    reaper = br.BasetempReaper(
        lambda: [("s8", True)], root=root, history=tmp_path / "daemon" / br.HISTORY_NAME,
        background=False, foreign=lambda: set(), pause=0.0,
        step=2, step_pause=0.25, sleep=lambda s: events.append(s),
    )
    [row] = reaper.reap(["s8"])

    assert not tree.exists()
    assert (row["workers"], row["files"], row["bytes"]) == (3, 3, 30)
    # One listing per directory: 1 top + 3 gateways + 3 test dirs.
    assert len(scans) == 7
    rests = [e for e in events if e != "rm"]
    assert rests and set(rests) == {0.25}
    # Never more than ``step`` removals (files or directories) between rests.
    run = 0
    for event in events:
        run = run + 1 if event == "rm" else 0
        assert run <= 2


def test_every_kind_of_pass_runs_on_the_one_reaper_thread(tmp_path, monkeypatch):
    _no_pool(monkeypatch)
    root = tmp_path / "t"
    _run_tree(root, "s951c0101000000")
    _aged(_run_tree(root, "s952w"), 0)
    _aged(_run_tree(root, "s952w2"), 24)
    reaper = _threaded(tmp_path, [("s951", True), ("s952", False)])
    seen: list = []
    for method in ("reap_boot", "reap_live", "reap"):
        real = getattr(reaper, method)

        def spy(*a, _real=real, _name=method, **k):
            seen.append((_name, threading.current_thread().name))
            return _real(*a, **k)

        monkeypatch.setattr(reaper, method, spy)

    async def scenario():
        clock = br.BasetempClock(reaper, poll=60.0, initial=0.0)
        reaper.reap_ended()
        reaper.session_exited(_session("s951"))
        clock.start()
        for _ in range(500):
            await asyncio.sleep(0.01)
            if clock.last is not None:
                break
        await clock.shutdown()
        return clock.last

    rows = asyncio.run(scenario())
    assert _until(lambda: {name for name, _t in seen} == {"reap_boot", "reap_live", "reap"})
    assert {thread for _name, thread in seen} == {"basetemp-reaper"}
    assert [Path(r["path"]).name for r in rows] == ["s952w2"]
    assert not any(t.name == "basetemp-reap" for t in threading.enumerate())


def test_the_clocks_first_pass_waits_for_the_boot_delay(tmp_path):
    root = tmp_path / "t"
    old = _aged(_run_tree(root, "s1w2"), 9)
    _aged(_run_tree(root, "s1w"), 0)
    reaper = _reaper(tmp_path, [("s1", False)])

    async def scenario():
        clock = br.BasetempClock(reaper, poll=60.0, initial=0.3)
        clock.start()
        await asyncio.sleep(0.1)
        early = old.exists()
        await clock.shutdown()
        return early

    assert asyncio.run(scenario()) is True
    assert old.exists()


def test_an_erase_cut_short_is_finished_and_recorded_once_by_the_next_boot(tmp_path, monkeypatch):
    root = tmp_path / "t"
    tree = _run_tree(root, "s961c0101000000", workers=4)
    sessions = [("s961", True)]
    real_unlink = br._unlink
    removed = [0]

    def dying(path):
        if removed[0] == 2:
            raise _Crash()
        removed[0] += 1
        real_unlink(path)

    monkeypatch.setattr(br, "_unlink", dying)
    with pytest.raises(_Crash):
        _reaper(tmp_path, sessions).session_exited(_session("s961"))
    monkeypatch.setattr(br, "_unlink", real_unlink)

    # Mid-erase: no tree under the basetemp name, a tombstone, no row yet.
    assert not tree.exists()
    [grave] = _graves(root)
    assert not (tmp_path / "daemon" / br.HISTORY_NAME).exists()

    _reaper(tmp_path, sessions).reap_ended()          # the next boot

    assert list(root.iterdir()) == []
    [row] = _rows(tmp_path)
    assert row["resumed"] is True
    assert row["outcome"] == "removed"
    assert row["path"] == tree.as_posix()
    assert row["session"] == "s961"
    assert row["files"] == 2                          # what was left: 4 - 2
    assert grave.name == f"{br.TOMBSTONE}{row['reap_id']}-{tree.name}"

    _reaper(tmp_path, sessions).reap_ended()          # and the one after
    assert len(_rows(tmp_path)) == 1


def test_a_crash_after_the_row_leaves_an_empty_tombstone_and_no_second_row(tmp_path, monkeypatch):
    root = tmp_path / "t"
    _run_tree(root, "s962c0101000000")
    sessions = [("s962", True)]
    real_rmdir = br._rmdir

    def dying(path):
        if Path(path).parent == root:
            raise _Crash()                            # the tombstone itself
        real_rmdir(path)

    monkeypatch.setattr(br, "_rmdir", dying)
    with pytest.raises(_Crash):
        _reaper(tmp_path, sessions).session_exited(_session("s962"))
    monkeypatch.setattr(br, "_rmdir", real_rmdir)

    [grave] = _graves(root)
    assert list(grave.iterdir()) == []
    [row] = _rows(tmp_path)
    assert row["outcome"] == "removed"

    _reaper(tmp_path, sessions).reap_ended()

    assert list(root.iterdir()) == []
    assert _rows(tmp_path) == [row]


def test_a_locked_tombstone_gets_a_removed_row_once_it_finally_goes(tmp_path, monkeypatch):
    root = tmp_path / "t"
    _run_tree(root, "s963c0101000000")
    sessions = [("s963", True)]
    real_unlink = br._unlink

    def refusing(path):
        if "popen-gw0" in path:
            raise PermissionError(path)
        real_unlink(path)

    monkeypatch.setattr(br, "_unlink", refusing)
    _reaper(tmp_path, sessions).session_exited(_session("s963"))
    _reaper(tmp_path, sessions).reap_ended()          # still locked: no new row
    assert [r["outcome"] for r in _rows(tmp_path)] == ["locked"]

    monkeypatch.setattr(br, "_unlink", real_unlink)
    _reaper(tmp_path, sessions).reap_ended()          # the handle was released

    assert list(root.iterdir()) == []
    rows = _rows(tmp_path)
    assert [r["outcome"] for r in rows] == ["locked", "removed"]
    assert rows[0]["reap_id"] == rows[1]["reap_id"]
    assert rows[1]["resumed"] is True


def test_a_tree_still_being_written_is_left_and_tried_again_later(tmp_path):
    root = tmp_path / "t"
    tree = _run_tree(root, "s971c0101000000")           # written just now
    reaper = br.BasetempReaper(
        lambda: [("s971", True)], root=root,
        history=tmp_path / "daemon" / br.HISTORY_NAME,
        background=False, foreign=lambda: set(), grants=lambda: set(),
        live_window=600.0,
    )
    assert reaper.reap(["s971"]) == []
    assert tree.is_dir()
    assert not (tmp_path / "daemon" / br.HISTORY_NAME).exists()

    _aged(tree, 1)                                     # the run has stopped
    rows = reaper.reap_live()                          # the deferred retry

    assert not tree.exists()
    assert [(r["session"], Path(r["path"]).name) for r in rows] == [("s971", tree.name)]


def test_liveness_is_judged_again_right_before_each_tree(tmp_path):
    # The pass selects s981's two trees, then the session is resumed while
    # the first one is being erased: the second must stay.
    root = tmp_path / "t"
    first = _run_tree(root, "s981c0101000000")
    second = _run_tree(root, "s981c0101000001")
    sessions = [("s981", True)]

    def rest(_seconds):
        sessions[:] = [("s981", False)]

    reaper = br.BasetempReaper(
        lambda: list(sessions), root=root,
        history=tmp_path / "daemon" / br.HISTORY_NAME,
        background=False, foreign=lambda: set(), grants=lambda: set(),
        pause=0.1, sleep=rest,
    )
    rows = reaper.reap(["s981"])

    assert not first.exists()
    assert second.is_dir()
    assert [Path(r["path"]).name for r in rows] == [first.name]


def test_a_window_grant_taken_mid_pass_keeps_the_rest(tmp_path):
    root = tmp_path / "t"
    first = _aged(_run_tree(root, "s29w4"), 9)
    second = _aged(_run_tree(root, "s29w5"), 8)
    _aged(_run_tree(root, "s29w"), 0)
    grants: set = set()
    reaper = br.BasetempReaper(
        lambda: [("s29", False)], root=root,
        history=tmp_path / "daemon" / br.HISTORY_NAME,
        background=False, foreign=lambda: set(), grants=lambda: set(grants),
        pause=0.1, sleep=lambda _s: grants.add("s29"),
    )
    rows = reaper.reap_live()

    assert len(rows) == 1
    assert first.exists() != second.exists()


def test_history_rows_are_appended_not_rewritten_after_the_first_write(tmp_path):
    history = tmp_path / "daemon" / br.HISTORY_NAME
    root = tmp_path / "t"
    for n in range(3):
        _run_tree(root, f"s99{n}c0101000000")
    reaper = _reaper(tmp_path, [(f"s99{n}", True) for n in range(3)])
    reaper.reap(["s990"])
    inode = history.stat().st_ino
    reaper.reap(["s991", "s992"])
    assert history.stat().st_ino == inode            # same file, appended to
    assert [r["session"] for r in _rows(tmp_path)] == ["s990", "s991", "s992"]
