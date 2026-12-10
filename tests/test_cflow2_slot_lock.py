"""A lock does not bring a run slot into being (claunch-q5pmp).

``claunch cflow2 -t <scope>`` in a directory with no run for that scope used
to make ``.cflow2/runs/<scope>/`` and its ``.lock`` on the way to failing, so
the *next* command in that directory read the empty slot as a damaged run
("run snapshot .../chart.json is missing"). The one path that creates a run --
``start`` -- still does.
"""

from __future__ import annotations

import os
import sys

import pytest

from claude_launcher.cflow2 import frontend, runtime, store

DEF = """\
cflow: 2
name: lock-demo
nodes:
  only: {prompt: do it}
body: only
"""


def test_lock_refuses_a_run_less_path_and_creates_nothing(tmp_path):
    st = store.RunStore(str(tmp_path), "s1")
    with pytest.raises(store.StoreError) as exc:
        with st.lock():
            pass
    assert "no cflow2 run in" in str(exc.value)
    assert not (tmp_path / ".cflow2").exists()


def test_a_start_still_brings_its_slot_into_being(tmp_path):
    chart = frontend.compile_text(DEF)
    payload = runtime.start(chart, cwd=str(tmp_path), scope="s1")
    assert payload["status"] == "running"
    runs = tmp_path / ".cflow2" / "runs"
    assert runs.is_dir()
    assert [p.name for p in runs.iterdir() if p.is_dir()]


def test_a_second_command_in_the_same_run_less_directory_creates_no_slot(tmp_path):
    """Twice refused, twice nothing: the failure does not accumulate slots
    whose files then read as a damaged run packaging (claunch-q5pmp)."""
    for _ in range(2):
        with pytest.raises(store.StoreError):
            with store.RunStore(str(tmp_path), "s1").lock():
                pass
    assert not (tmp_path / ".cflow2").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="the fake stands in for msvcrt")
def test_the_exclusive_lock_creates_its_file_once_and_keeps_it(tmp_path, monkeypatch):
    """The ``msvcrt`` branch of :func:`store._excl_lock`, exercised on POSIX.

    The Windows pool is the only place that branch really runs, so a typo in
    it costs a borrowed run to find. A fake ``msvcrt`` built on ``fcntl``
    checks what this module owns: the lock file is created on the first
    acquisition, kept across releases, excludes a second holder while held,
    and the descriptor's first byte names the holder (claunch-2kfj8).
    """
    import fcntl
    import types

    def locking(fd, mode, nbytes):
        if mode == fake.LK_UNLCK:
            fcntl.flock(fd, fcntl.LOCK_UN)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    fake = types.ModuleType("msvcrt")
    fake.LK_NBLCK, fake.LK_UNLCK = 1, 2
    fake.locking = locking
    monkeypatch.setitem(sys.modules, "msvcrt", fake)

    path = tmp_path / ".lock"
    with store._excl_lock(path, timeout=1.0):
        assert path.is_file()
        assert path.read_text(encoding="utf-8").startswith(str(os.getpid()))
        with pytest.raises(store.StoreError):
            with store._excl_lock(path, timeout=0.05):
                pass
    assert path.is_file()                     # kept, not unlinked
    with store._excl_lock(path, timeout=0.05):
        pass                                  # free again, same file


@pytest.mark.skipif(sys.platform != "win32", reason="the msvcrt lock branch")
def test_the_windows_lock_leaves_the_slot_directory_alone(tmp_path):
    """A lock is not a write to the run (claunch-2kfj8).

    ``_excl_lock`` used to create its file with ``O_CREAT | O_EXCL`` and
    unlink it on release, so each acquisition moved the slot directory's
    mtime -- and that directory is one of the files
    :func:`..daemon.thread_gates._signature` stats, so a quiet clock pass
    changed the signature a cached status read is keyed by
    (``test_a_quiet_tick_and_a_journal_append_do_not_move_the_signature``
    was red on the Windows pool for this). The lock file is created once and
    kept, as ``_flock`` does on POSIX.
    """
    chart = frontend.compile_text(DEF)
    runtime.start(chart, cwd=str(tmp_path), scope="s1")
    st = store.RunStore(str(tmp_path), "s1")
    before = os.stat(st.dir)
    for _ in range(2):
        with st.lock():
            pass
    after = os.stat(st.dir)
    assert (before.st_ino, before.st_size, before.st_mtime_ns) == \
           (after.st_ino, after.st_size, after.st_mtime_ns)
    assert (st.dir / store.LOCK_FILE).is_file()

