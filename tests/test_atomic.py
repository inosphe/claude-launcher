"""The retry in :mod:`claude_launcher.atomic` -- that it fires, and that it stops.

The bug this covers is Windows-only and timing-shaped, so the tests are built to
be the opposite: the mechanism is pinned once against the real syscall, and the
retry policy is then driven by a stub, so nothing here waits on a scanner to let
go of a file. A flaky test for a flake is not a fix.
"""

from __future__ import annotations

import os
import sys

import pytest

from claude_launcher import atomic

WINDOWS = sys.platform == "win32"
windows_only = pytest.mark.skipif(not WINDOWS, reason="WinError 5 is Windows-only")


def _perm(winerror: int) -> OSError:
    """The exception ``os.replace`` raises when a holder blocks the delete.

    Built through ``OSError``'s four-argument form so CPython picks the same
    subclass it would pick for a real one -- which is not always
    ``PermissionError``, and is the reason the module keys on ``winerror``.
    """
    return OSError(13, "Access is denied", None, winerror)


@windows_only
def test_the_mechanism_this_absorbs_is_real(tmp_path):
    """A plain open handle on the destination is enough to make it WinError 5.

    Without this the module could be retrying something that never happens.
    ``open()`` does not ask for ``FILE_SHARE_DELETE``, so the replace cannot
    delete the destination -- that is the whole bug, in three lines.
    """
    dest = tmp_path / "doc.yaml"
    dest.write_text("old", encoding="utf-8")
    src = tmp_path / "doc.tmp"
    src.write_text("new", encoding="utf-8")

    with open(dest, encoding="utf-8"):
        with pytest.raises(PermissionError) as caught:
            os.replace(src, dest)

    assert caught.value.winerror in atomic.TRANSIENT


@windows_only
def test_a_holder_that_lets_go_costs_a_retry_not_a_failure(tmp_path, monkeypatch):
    """Two refusals then success: the caller sees a completed replace."""
    dest = tmp_path / "doc.yaml"
    src = tmp_path / "doc.tmp"
    src.write_text("new", encoding="utf-8")
    real = os.replace
    calls = []

    def flaky(a, b):
        calls.append((a, b))
        if len(calls) <= 2:
            raise _perm(5)
        return real(a, b)

    monkeypatch.setattr(atomic.os, "replace", flaky)
    monkeypatch.setattr(atomic, "BACKOFF", (0.0, 0.0, 0.0))

    atomic.replace(src, dest)

    assert len(calls) == 3
    assert dest.read_text(encoding="utf-8") == "new"
    assert not src.exists()


@windows_only
def test_a_holder_that_never_lets_go_still_raises(tmp_path, monkeypatch):
    """The budget is bounded, and what comes out is the original error.

    A retry that never gives up would trade a loud flake for a silent hang, and
    a retry that swallowed the error would hide a real ACL problem.
    """
    dest = tmp_path / "doc.yaml"
    src = tmp_path / "doc.tmp"
    src.write_text("new", encoding="utf-8")
    calls = []

    def always(a, b):
        calls.append((a, b))
        raise _perm(5)

    monkeypatch.setattr(atomic.os, "replace", always)
    monkeypatch.setattr(atomic, "BACKOFF", (0.0, 0.0, 0.0))

    with pytest.raises(PermissionError) as caught:
        atomic.replace(src, dest)

    assert caught.value.winerror == 5
    assert len(calls) == len(atomic.BACKOFF) + 1


@windows_only
@pytest.mark.parametrize(
    "winerror, kind",
    [
        (19, PermissionError),  # ERROR_WRITE_PROTECT -- a PermissionError...
        (1314, OSError),  # ...ERROR_PRIVILEGE_NOT_HELD -- and this one is not
    ],
)
def test_a_refusal_that_is_not_transient_is_answered_at_once(
    tmp_path, monkeypatch, winerror, kind
):
    """A wrong ACL is a real answer; retrying it only delays the report.

    Both codes are checked because CPython decides the exception's *class* from
    a winerror table, and the retry must not inherit that decision: 19 arrives
    as ``PermissionError`` and 1314 as a bare ``OSError``, and neither is
    transient, so both must come straight back out.
    """
    dest = tmp_path / "doc.yaml"
    src = tmp_path / "doc.tmp"
    src.write_text("new", encoding="utf-8")
    calls = []

    def denied(a, b):
        calls.append((a, b))
        raise _perm(winerror)

    monkeypatch.setattr(atomic.os, "replace", denied)

    with pytest.raises(kind) as caught:
        atomic.replace(src, dest)

    assert type(caught.value) is kind
    assert len(calls) == 1


def test_the_ordinary_path_is_one_call(tmp_path, monkeypatch):
    """Nothing is retried when nothing refuses -- POSIX included."""
    dest = tmp_path / "doc.yaml"
    src = tmp_path / "doc.tmp"
    src.write_text("new", encoding="utf-8")
    calls = []
    real = os.replace

    def counted(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(atomic.os, "replace", counted)

    atomic.replace(src, dest)

    assert len(calls) == 1
    assert dest.read_text(encoding="utf-8") == "new"


# --------------------------------------------------------------------- #
# scratch(): the other half of an atomic write
# --------------------------------------------------------------------- #


def test_two_writers_of_one_document_get_two_scratch_files(tmp_path):
    """The defect this fixes, stated as the thing that must not happen.

    Four of the five callers named the scratch after the target alone, so two
    writers of the same document shared one path: the second overwrote the
    first's bytes, and whichever renamed last put *its* document in place with
    nobody's error to show for it. Two open scratches must be two files.
    """
    dest = tmp_path / "doc.yaml"

    with atomic.scratch(dest) as first, atomic.scratch(dest) as second:
        assert first != second
        first.write_text("first", encoding="utf-8")
        second.write_text("second", encoding="utf-8")
        assert first.read_text(encoding="utf-8") == "first"
        assert second.read_text(encoding="utf-8") == "second"
        atomic.replace(second, dest)
        atomic.replace(first, dest)

    assert dest.read_text(encoding="utf-8") == "first"


def test_the_scratch_sits_beside_its_target(tmp_path):
    """Same directory, so the rename stays inside one filesystem and atomic."""
    dest = tmp_path / "sub" / "doc.yaml"

    with atomic.scratch(dest) as tmp:
        assert tmp.parent == dest.parent
        assert tmp.name.startswith(dest.name + ".")
        assert tmp.name.endswith(".tmp")
        assert tmp.exists()  # mkstemp creates it O_EXCL


def test_a_failed_write_leaves_no_litter(tmp_path):
    """A unique name is one nobody reuses, so it must not survive its writer."""
    dest = tmp_path / "doc.yaml"
    seen = {}

    with pytest.raises(ValueError):
        with atomic.scratch(dest) as tmp:
            seen["path"] = tmp
            tmp.write_text("half", encoding="utf-8")
            raise ValueError("the caller gave up")

    assert not seen["path"].exists()
    # scoped to this module's litter: the repo's own fixtures seed tmp_path
    assert list(tmp_path.glob(dest.name + ".*.tmp")) == []


def test_a_scratch_that_was_renamed_away_is_not_an_error(tmp_path):
    """The ordinary path: replace consumed it, so there is nothing to remove."""
    dest = tmp_path / "doc.yaml"

    with atomic.scratch(dest) as tmp:
        tmp.write_text("new", encoding="utf-8")
        atomic.replace(tmp, dest)

    assert dest.read_text(encoding="utf-8") == "new"
    assert list(tmp_path.glob(dest.name + ".*.tmp")) == []


def test_a_reader_refused_by_a_replace_in_flight_is_retried(tmp_path, monkeypatch):
    """claunch-labxh.1: a read that lands inside a writer's replace is retried."""
    # _read_refused retries EACCES only on Windows (the errno a sharing refusal
    # carries there), so the platform is pinned for this Windows-specific case.
    monkeypatch.setattr(atomic.sys, "platform", "win32")
    doc = tmp_path / "pool.json"
    doc.write_text("whole", encoding="utf-8")
    real = type(doc).read_text
    calls = []

    def flaky(self, *args, **kwargs):
        calls.append(1)
        if len(calls) < 3:
            raise _perm(5)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(type(doc), "read_text", flaky)
    monkeypatch.setattr(atomic.time, "sleep", lambda _s: None)
    assert atomic.read_text(doc) == "whole"
    assert len(calls) == 3


def test_a_missing_file_is_answered_at_once_by_read_text(tmp_path, monkeypatch):
    sleeps = []
    monkeypatch.setattr(atomic.time, "sleep", sleeps.append)
    with pytest.raises(FileNotFoundError):
        atomic.read_text(tmp_path / "absent.json")
    assert sleeps == []


def test_a_reader_that_is_never_let_in_raises_the_original_error(tmp_path, monkeypatch):
    doc = tmp_path / "pool.json"
    doc.write_text("x", encoding="utf-8")

    def always(self, *args, **kwargs):
        raise _perm(5)

    monkeypatch.setattr(type(doc), "read_text", always)
    monkeypatch.setattr(atomic.time, "sleep", lambda _s: None)
    with pytest.raises(OSError) as info:
        atomic.read_text(doc)
    assert info.value.winerror == 5 if WINDOWS else True


@windows_only
def test_a_read_refused_with_errno_only_is_retried(tmp_path, monkeypatch):
    """open() reports the sharing refusal as EACCES without a winerror."""
    doc = tmp_path / "pool.json"
    doc.write_text("whole", encoding="utf-8")
    real = type(doc).read_text
    calls = []

    def flaky(self, *args, **kwargs):
        calls.append(1)
        if len(calls) < 2:
            raise PermissionError(13, "Permission denied")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(type(doc), "read_text", flaky)
    monkeypatch.setattr(atomic.time, "sleep", lambda _s: None)
    assert atomic.read_text(doc) == "whole"


@windows_only
def test_plan_aggregators_and_routing_writes_retry_a_refused_replace(
    tmp_path, monkeypatch
):
    """The two writers the full sweep failed in go through the retry (claunch-6p28b.1).

    ``Aggregators.bind`` and ``routing._write_atomic`` called ``os.replace``
    directly, so one WinError 5 failed the write. Each now rides
    :func:`atomic.replace`, so two refusals cost a retry, and neither leaves a
    scratch file behind.
    """
    from claude_launcher import routing
    from claude_launcher.daemon import plan_api

    real = os.replace
    state = {"left": 0}

    def flaky(a, b):
        if state["left"] > 0:
            state["left"] -= 1
            raise _perm(5)
        return real(a, b)

    monkeypatch.setattr(atomic.os, "replace", flaky)
    monkeypatch.setattr(atomic, "BACKOFF", (0.0, 0.0, 0.0))

    state["left"] = 2
    target = tmp_path / "users.json"
    routing._write_atomic(target, '{"a": 1}')
    assert target.read_text(encoding="utf-8") == '{"a": 1}'

    state["left"] = 2
    agg = plan_api.Aggregators(tmp_path / "plan_aggregators.json")
    row = agg.bind("proj", "s1", "p")
    assert row["session"] == "s1"
    assert "proj" in agg.load()

    assert state["left"] == 0
    assert not list(tmp_path.glob("*.tmp"))


# --------------------------------------------------------------------- #
# replace(): writers of one process take turns on one destination
# --------------------------------------------------------------------- #


def _overlap_probe(monkeypatch):
    """Stub ``os.replace`` with one that records how many calls onto the same
    destination were in flight at once. The sleep holds each call open long
    enough that unserialised threads are certain to meet inside it."""
    import threading
    import time

    real = os.replace
    guard = threading.Lock()
    state = {"now": 0, "peak": 0}

    def probe(a, b):
        with guard:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        try:
            time.sleep(0.005)
            return real(a, b)
        finally:
            with guard:
                state["now"] -= 1

    monkeypatch.setattr(atomic.os, "replace", probe)
    return state


def _replace_from_threads(tmp_path, n=16):
    import threading

    dest = tmp_path / "doc.json"
    errors = []
    start = threading.Barrier(n)

    def write(i):
        try:
            with atomic.scratch(dest) as tmp:
                tmp.write_text(str(i), encoding="utf-8")
                start.wait(10)
                atomic.replace(tmp, dest)
        except Exception as exc:  # noqa: BLE001 - the test counts them
            errors.append(repr(exc))

    threads = [threading.Thread(target=write, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return dest, errors


def test_replaces_onto_one_destination_never_overlap(tmp_path, monkeypatch):
    """Sweep 497592a6: 100 threads of one process replacing one file met inside
    ``MoveFileEx`` and the losers ran out of retries (25 of 30 runs raised).
    Within a process the replaces onto one path are serialised."""
    state = _overlap_probe(monkeypatch)
    dest, errors = _replace_from_threads(tmp_path)
    assert errors == []
    assert state["peak"] == 1
    assert dest.read_text(encoding="utf-8").isdigit()


def test_the_probe_sees_the_overlap_the_lock_removes(tmp_path, monkeypatch):
    """The comparison: the same threads with the lock taken away do overlap,
    so the test above measures the lock and not a probe too slow to notice."""
    import contextlib

    state = _overlap_probe(monkeypatch)
    monkeypatch.setattr(atomic, "_dest_lock", lambda _dest: contextlib.nullcontext())
    _replace_from_threads(tmp_path)
    assert state["peak"] > 1


def test_the_backoff_sleep_is_taken_outside_the_lock(tmp_path, monkeypatch):
    """A writer waiting out a holder must not keep its stripe locked: the other
    destinations that hash to it would wait for a holder they do not have.

    The lock-versus-sleep order is not Windows-specific, so this runs on every
    platform: outside Windows ``OSError`` drops the fourth constructor argument
    and has no ``winerror`` attribute, so it is set on the instance here to
    put the refusal on the retry path (claunch-y3fxf.1.4)."""
    dest = tmp_path / "doc.yaml"
    src = tmp_path / "doc.tmp"
    src.write_text("new", encoding="utf-8")
    real = os.replace
    state = {"left": 2}
    held = []

    def flaky(a, b):
        if state["left"] > 0:
            state["left"] -= 1
            exc = _perm(5)
            exc.winerror = 5
            raise exc
        return real(a, b)

    lock = atomic._dest_lock(dest)
    monkeypatch.setattr(atomic.os, "replace", flaky)
    monkeypatch.setattr(atomic.time, "sleep", lambda _s: held.append(lock.locked()))

    atomic.replace(src, dest)

    assert held == [False, False]
    assert not lock.locked()
    assert dest.read_text(encoding="utf-8") == "new"


def test_one_destination_spelled_two_ways_is_one_lock(tmp_path):
    """The key is the normalised absolute path: a relative spelling with a
    ``..`` in it, and on Windows a change of case or separator, is the same
    file and so the same lock."""
    dest = tmp_path / "sub" / "doc.json"
    other = tmp_path / "sub" / "x" / ".." / "doc.json"
    assert atomic._dest_lock(dest) is atomic._dest_lock(str(other))
    if WINDOWS:
        assert atomic._dest_lock(dest) is atomic._dest_lock(str(dest).upper().replace("\\", "/"))


@windows_only
def test_many_threads_replacing_one_file_for_real_do_not_raise(tmp_path):
    """The sweep's shape against the real syscall: 100 writers, one file."""
    import threading

    dest = tmp_path / "start-failure.json"
    errors = []

    def write(i):
        try:
            with atomic.scratch(dest) as tmp:
                tmp.write_text(str(i), encoding="utf-8")
                atomic.replace(tmp, dest)
        except Exception as exc:  # noqa: BLE001 - the test counts them
            errors.append(repr(exc))

    threads = [threading.Thread(target=write, args=(i,)) for i in range(100)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert errors == []
    assert not list(tmp_path.glob("*.tmp"))
