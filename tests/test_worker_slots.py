"""Checkout slots of the pool worker (claunch-i5bqz.41): reuse, the stamp that
lets setup be left out, one lease per slot, and the clean-up paths."""

from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest

from claude_launcher import reposync, worker_lease as wl, worker_slots as slots

from _pool_daemon import make_repo

PLATFORM = {"os": "linux", "arch": "x86_64", "python": "3.12.1"}
SUITE = {"tests/test_ok.py": "def test_ok():\n    assert True\n",
         "package-lock.json": "{}\n"}


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def _commit(repo, rel, text):
    (repo / rel).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"change {rel}")
    return _git(repo, "rev-parse", "HEAD"), _git(repo, "rev-parse", "HEAD^{tree}")


def _setup_cmd(log, extra=""):
    """A setup that records each run in ``log`` (outside the checkout)."""
    code = f"open({str(log)!r}, 'a').write('x'); {extra}"
    return [sys.executable, "-c", code]


def _lease(repo, sha, tree, lease_id, job=None):
    lease = {"lease_id": lease_id, "job": {
        "job_id": "j-" + lease_id, "kind": "targeted", "workspace": "ws", "commit": sha,
        "tree": tree, "files": ["tests/test_ok.py"]}}
    lease["job"].update(job or {})
    return lease


def _run(tmp_path, repo, sha, tree, lease_id, *, setup, job=None):
    posted = []

    async def post(path, body):
        posted.append((path, body))
        return 200, {"accepted": True}

    ws = {"path": str(repo), "python": sys.executable, "setup": setup}
    run = wl.LeaseRun(_lease(repo, sha, tree, lease_id, job), post=post, workspace=ws,
                      width=1, platform=PLATFORM, root=tmp_path / "runs")
    asyncio.run(run.run())
    return next(b for p, b in posted if p.endswith("/result"))


def _slot_dirs(name="ws"):
    base = slots.slots_root() / name
    return sorted(p.name for p in base.iterdir()) if base.exists() else []


def test_a_second_lease_reuses_the_slot_and_leaves_setup_out(tmp_path):
    repo, sha, tree = make_repo(tmp_path, SUITE)
    log = tmp_path / "setup.log"
    cmd = _setup_cmd(log)
    first = _run(tmp_path, repo, sha, tree, "l-1", setup=cmd)
    second = _run(tmp_path, repo, sha, tree, "l-2", setup=cmd)
    assert (first["outcome"], second["outcome"]) == ("passed", "passed")
    assert log.read_text() == "x"
    assert (first["setup"]["skipped"], first["setup"]["reason"], first["setup"]["slot"]) == \
        (False, "no stamp", 1)
    assert (second["setup"]["skipped"], second["setup"]["reason"], second["setup"]["slot"]) == \
        (True, "stamp holds", 1)
    assert second["setup"]["steps"] == []
    assert _slot_dirs() == ["1"]
    assert not (tmp_path / "runs" / "l-2").exists()


def test_a_changed_input_file_runs_setup_again(tmp_path):
    repo, sha, tree = make_repo(tmp_path, SUITE)
    log = tmp_path / "setup.log"
    cmd = _setup_cmd(log)
    _run(tmp_path, repo, sha, tree, "l-1", setup=cmd)
    sha2, tree2 = _commit(repo, "package-lock.json", '{"changed": true}\n')
    second = _run(tmp_path, repo, sha2, tree2, "l-2", setup=cmd)
    assert (second["setup"]["skipped"], second["setup"]["reason"]) == (False, "input files changed")
    assert log.read_text() == "xx"


def test_a_changed_plan_runs_setup_again(tmp_path):
    repo, sha, tree = make_repo(tmp_path, SUITE)
    log = tmp_path / "setup.log"
    _run(tmp_path, repo, sha, tree, "l-1", setup=_setup_cmd(log))
    second = _run(tmp_path, repo, sha, tree, "l-2", setup=_setup_cmd(log, "pass"))
    assert (second["setup"]["skipped"], second["setup"]["reason"]) == (False, "plan changed")


def test_a_nested_environment_directory_is_kept_and_its_loss_is_noticed(tmp_path):
    repo, sha, tree = make_repo(tmp_path, SUITE)
    log = tmp_path / "setup.log"
    cmd = _setup_cmd(log, "import os; os.makedirs('pkg/a/node_modules/dep', exist_ok=True)")
    first = _run(tmp_path, repo, sha, tree, "l-1", setup=cmd)
    nested = slots.slots_root() / "ws" / "1" / "checkout" / "pkg" / "a" / "node_modules"
    assert first["setup"]["reason"] == "no stamp" and nested.is_dir()
    second = _run(tmp_path, repo, sha, tree, "l-2", setup=cmd)
    # git clean left the nested directory alone, and the stamp still held.
    assert second["setup"]["skipped"] is True and nested.is_dir()
    import shutil

    shutil.rmtree(nested)
    third = _run(tmp_path, repo, sha, tree, "l-3", setup=cmd)
    assert (third["setup"]["skipped"], third["setup"]["reason"]) == \
        (False, "environment directory missing")
    assert nested.is_dir()


def test_untracked_files_do_not_survive_into_the_next_lease(tmp_path):
    repo, sha, tree = make_repo(tmp_path, SUITE)
    first = _run(tmp_path, repo, sha, tree, "l-1",
                 setup=_setup_cmd(tmp_path / "s.log", "open('stray.txt', 'w').write('x')"))
    assert first["outcome"] == "passed"
    stray = slots.slots_root() / "ws" / "1" / "checkout" / "stray.txt"
    assert stray.exists()
    _run(tmp_path, repo, sha, tree, "l-2", setup=_setup_cmd(tmp_path / "s.log"))
    assert not stray.exists()


def test_a_baseline_job_runs_in_a_fresh_checkout(tmp_path):
    repo, sha, tree = make_repo(tmp_path, SUITE)
    log = tmp_path / "setup.log"
    cmd = _setup_cmd(log)
    _run(tmp_path, repo, sha, tree, "l-1", setup=cmd)
    result = _run(tmp_path, repo, sha, tree, "l-2", setup=cmd,
                  job={"origin": {"by": "pool-baseline"}})
    assert result["outcome"] == "passed"
    assert (result["setup"]["slot"], result["setup"]["skipped"]) == (None, False)
    assert log.read_text() == "xx"
    assert _slot_dirs() == ["1"]


def test_a_lease_that_was_cut_short_removes_its_slot(tmp_path):
    repo, sha, tree = make_repo(tmp_path, {
        **SUITE, "tests/test_slow.py": "import time\n\n\ndef test_slow():\n    time.sleep(30)\n"})
    posted = []

    async def post(path, body):
        posted.append((path, body))
        return 200, {"accepted": True}

    lease = _lease(repo, sha, tree, "l-1")
    lease["job"]["files"] = ["tests/test_slow.py"]
    ws = {"path": str(repo), "python": sys.executable, "setup": _setup_cmd(tmp_path / "s.log")}
    run = wl.LeaseRun(lease, post=post, workspace=ws, width=1, platform=PLATFORM,
                      root=tmp_path / "runs")

    async def scenario():
        task = asyncio.ensure_future(run.run())
        for _ in range(300):
            if run.phase == "testing":
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert _slot_dirs() == []


# ------------------------------------------------------------------ the slots themselves


def _acquire(repo, sha, say=None):
    return slots.acquire("ws", str(repo), sha, say or (lambda line: None))


def test_two_leases_at_once_get_two_slots_and_the_lowest_free_one_is_reused(tmp_path):
    repo, sha, _ = make_repo(tmp_path, SUITE)
    one, two = _acquire(repo, sha), _acquire(repo, sha)
    assert (one.number, two.number) == (1, 2)
    slots.release(one, print)
    three = _acquire(repo, sha)
    assert three.number == 1 and not three.created
    slots.release(two, print)
    slots.release(three, print)


def test_a_dirty_slot_is_removed_on_release(tmp_path):
    repo, sha, _ = make_repo(tmp_path, SUITE)
    slot = _acquire(repo, sha)
    slot.dirty = True
    slots.release(slot, print)
    assert _slot_dirs() == []
    assert "ws/1/checkout" not in _git(repo, "worktree", "list", "--porcelain")


def test_a_slot_that_cannot_be_reset_is_discarded_and_the_next_one_serves(tmp_path, monkeypatch):
    """The Windows case: a file the ended process still maps makes the reset
    and the removal fail."""
    repo, sha, _ = make_repo(tmp_path, SUITE)
    slots.release(_acquire(repo, sha), print)
    real_reset, real_remove = slots._reset, slots._remove_tree

    def refuse(checkout, commit):
        raise reposync.SyncError("error: unable to unlink old 'node_modules/x.node': Access denied")

    monkeypatch.setattr(slots, "_reset", refuse)
    monkeypatch.setattr(slots, "_remove_tree", lambda path: False)
    said = []
    slot = _acquire(repo, sha, said.append)
    assert slot.number == 2 and slot.created
    assert any("slot 1 is discarded" in line for line in said)
    assert (slots.slots_root() / "ws" / "1" / slots.DISCARDED).exists()
    slots.release(slot, print)
    # A later lease passes the discarded slot over while it cannot be removed.
    monkeypatch.setattr(slots, "_reset", real_reset)
    again = _acquire(repo, sha)
    assert again.number == 2
    slots.release(again, print)

    monkeypatch.setattr(slots, "_remove_tree", real_remove)
    assert slots.prune(["ws"], print) == 1
    assert _slot_dirs() == ["2"]


def test_removing_a_workspace_removes_its_slots_but_not_one_in_use(tmp_path):
    repo, sha, _ = make_repo(tmp_path, SUITE)
    free, busy = _acquire(repo, sha), _acquire(repo, sha)
    slots.release(free, print)
    assert slots.remove_workspace("ws", print) == 1
    assert _slot_dirs() == ["2"]
    slots.release(busy, print)
    assert slots.remove_workspace("ws", print) == 1
    assert _slot_dirs() == []
    assert "slots/ws" not in _git(repo, "worktree", "list", "--porcelain")


def test_prune_removes_the_slots_of_workspaces_the_worker_no_longer_has(tmp_path):
    repo, sha, _ = make_repo(tmp_path, SUITE)
    slots.release(_acquire(repo, sha), print)
    slots.release(slots.acquire("gone", str(repo), sha, print), print)
    assert slots.prune(["ws"], print) == 1
    assert _slot_dirs("ws") == ["1"] and _slot_dirs("gone") == []


def test_a_slot_whose_worktree_belongs_to_another_clone_is_recreated(tmp_path):
    repo, sha, _ = make_repo(tmp_path, SUITE)
    slots.release(_acquire(repo, sha), print)
    other = tmp_path / "other"
    other.mkdir()
    subprocess.run(["git", "clone", "-q", str(repo), str(other / "clone")], check=True)
    slot = slots.acquire("ws", str(other / "clone"), sha, print)
    assert slot.number == 1 and slot.created
    slots.release(slot, print)


# ------------------------------------------------------ a checkout that fails the same way
# claunch-efwmg: lease l-6c37fb74be (2026-12-16) discarded 31 slots, each with
# the same LFS error, until the daemon reclaimed it 30 minutes later.

#: Two error lines of that lease's checkout.log, as the slot discarded them.
REAL_SLOT_ROOT = r"C:\Users\NCCloudUser\.claude-launcher\worker\slots\shelter-zero-2"
REAL_ERRORS = [
    rf"git worktree add --detach {REAL_SLOT_ROOT}\{n}\checkout "
    "0771d1500ffc5b6b488e277031fd482fa11a04e8: fatal: "
    "Content/DataAssets/AS_Zombie_Common.uasset: smudge filter lfs failed"
    for n in (1, 2)]


def test_the_two_real_error_lines_give_one_key():
    from pathlib import PureWindowsPath

    keys = {slots.error_key(text, PureWindowsPath(REAL_SLOT_ROOT, str(n)))
            for n, text in zip((1, 2), REAL_ERRORS)}
    assert len(keys) == 1
    key = keys.pop()
    assert "<slot>" in key and "shelter-zero-2\\1" not in key
    assert key.endswith("smudge filter lfs failed")
    # A different error is a different key.
    other = REAL_ERRORS[0].replace("smudge filter lfs failed", "unable to create file")
    assert slots.error_key(other, PureWindowsPath(REAL_SLOT_ROOT, "1")) != key


def _failing_add(monkeypatch, errors):
    """``add_detached`` fails with ``errors(n)`` for slot n; None succeeds."""
    tried = []
    real = slots.test_exec.add_detached

    def add(repo, checkout, sha):
        number = int(checkout.parent.name)
        tried.append(number)
        error = errors(number)
        if error is None:
            return real(repo, checkout, sha)
        raise RuntimeError(f"git worktree add --detach {checkout} {sha}: {error}")

    monkeypatch.setattr(slots.test_exec, "add_detached", add)
    return tried


def test_the_same_error_twice_stops_the_acquisition(tmp_path, monkeypatch):
    repo, sha, _ = make_repo(tmp_path, SUITE)
    tried = _failing_add(monkeypatch, lambda n: "fatal: x.uasset: smudge filter lfs failed")
    said = []
    with pytest.raises(slots.CheckoutFailed) as caught:
        _acquire(repo, sha, said.append)
    assert tried == [1, 2]
    assert caught.value.attempts == 2
    assert caught.value.error.endswith("fatal: x.uasset: smudge filter lfs failed")
    assert isinstance(caught.value, slots.SlotError)
    assert any("no more slots are tried" in line for line in said)


def test_the_repeat_count_is_the_callers(tmp_path, monkeypatch):
    repo, sha, _ = make_repo(tmp_path, SUITE)
    tried = _failing_add(monkeypatch, lambda n: "fatal: the same")
    with pytest.raises(slots.CheckoutFailed):
        slots.acquire("ws", str(repo), sha, lambda line: None, repeat=3)
    assert tried == [1, 2, 3]


def test_different_errors_go_on_to_the_next_slot(tmp_path, monkeypatch):
    repo, sha, _ = make_repo(tmp_path, SUITE)
    tried = _failing_add(monkeypatch, lambda n: {1: "fatal: one", 2: "fatal: two"}.get(n))
    slot = _acquire(repo, sha)
    assert tried == [1, 2, 3] and slot.number == 3
    slots.release(slot, print)


def test_a_lease_whose_checkout_fails_the_same_way_is_released_with_the_error(tmp_path, monkeypatch):
    repo, sha, tree = make_repo(tmp_path, SUITE)
    _failing_add(monkeypatch, lambda n: "fatal: x.uasset: smudge filter lfs failed")
    posted = []

    async def post(path, body):
        posted.append((path, body))
        return 200, {"accepted": True}

    ws = {"path": str(repo), "python": sys.executable, "setup": None}
    run = wl.LeaseRun(_lease(repo, sha, tree, "l-cf", {"checkout_repeat": 2}), post=post,
                      workspace=ws, width=1, platform=PLATFORM, root=tmp_path / "runs")
    verdict = asyncio.run(run.run())
    assert verdict.startswith("released: checkout failed 2 time(s)")
    assert not any(p.endswith("/result") for p, _ in posted)
    body = next(b for p, b in posted if p.endswith("/release"))
    assert body["checkout_failed"]["attempts"] == 2
    assert body["checkout_failed"]["error"].endswith("smudge filter lfs failed")


@pytest.mark.parametrize("value, want", [(3, 3), (None, 2), (0, 2), (True, 2), ("4", 2)])
def test_the_lease_carries_the_repeat_count(value, want):
    assert wl.checkout_repeat_of({} if value is None else {"checkout_repeat": value}) == want


# ---- last use, idle slots and free disk (claunch-f4ucp) ---------------------- #

def test_taking_and_giving_back_a_slot_records_its_last_use(tmp_path):
    repo, sha, _ = make_repo(tmp_path, SUITE)
    slot = _acquire(repo, sha)
    taken = slots.last_used(slot.dir)
    assert (slot.dir / slots.USED).exists() and taken > 0
    slots.mark_used(slot.dir, now=1000)
    slots.release(slot, print)
    assert slots.last_used(slot.dir) >= taken


def test_a_slot_without_the_stamp_is_dated_by_its_files(tmp_path):
    slot_dir = tmp_path / "slot"
    (slot_dir / slots.CHECKOUT).mkdir(parents=True)
    assert slots.last_used(slot_dir) > 0
    (slot_dir / slots.USED).write_text("not a number")
    assert slots.last_used(slot_dir) > 0


def test_idle_slots_go_and_recent_or_held_ones_stay(tmp_path):
    repo, sha, _ = make_repo(tmp_path, SUITE)
    one, two, three = _acquire(repo, sha), _acquire(repo, sha), _acquire(repo, sha)
    slots.release(one, print)
    slots.release(two, print)
    now = 10 * 86400 + 5000.0
    slots.mark_used(one.dir, now=now - 8 * 86400)   # idle for 8 days
    slots.mark_used(two.dir, now=now - 2 * 86400)   # used 2 days ago
    slots.mark_used(three.dir, now=now - 30 * 86400)  # old stamp, but held
    said = []
    removed = slots.prune_idle(7, said.append, now=now)
    assert [p.name for p in removed] == ["1"]
    assert _slot_dirs() == ["2", "3"]
    assert any("removed idle slot" in line and "1970-" in line for line in said)
    slots.release(three, print)
    assert slots.prune_idle(0, print, now=now) == []
    assert _slot_dirs() == ["2", "3"]


def test_low_disk_removes_free_slots_oldest_use_first_until_enough(tmp_path, monkeypatch):
    repo, sha, _ = make_repo(tmp_path, SUITE)
    a, b, c, held = (_acquire(repo, sha) for _ in range(4))
    for slot in (a, b, c):
        slots.release(slot, print)
    slots.mark_used(a.dir, now=3000)
    slots.mark_used(b.dir, now=1000)   # oldest
    slots.mark_used(c.dir, now=2000)
    slots.mark_used(held.dir, now=1)   # older still, but a lease holds it
    free = {"mb": 100.0}
    real = slots._try_remove

    def removing(slot_dir, say):
        free["mb"] += 50
        return real(slot_dir, say)

    monkeypatch.setattr(slots, "_try_remove", removing)
    said = []
    removed = slots.prune_for_disk(180, said.append, free=lambda: free["mb"])
    monkeypatch.setattr(slots, "_try_remove", real)
    assert [p.name for p in removed] == ["2", "3"]
    assert _slot_dirs() == ["1", "4"]
    assert any("for free disk" in line and "50 MB freed" in line for line in said)
    slots.release(held, print)


def test_low_disk_with_nothing_free_removes_nothing(tmp_path):
    repo, sha, _ = make_repo(tmp_path, SUITE)
    held = _acquire(repo, sha)
    assert slots.prune_for_disk(10 ** 9, print, free=lambda: 1.0) == []
    assert _slot_dirs() == ["1"]
    slots.release(held, print)
    # Enough free disk, or no measurement: nothing to do.
    assert slots.prune_for_disk(100, print, free=lambda: 200.0) == []
    assert slots.prune_for_disk(100, print, free=lambda: None) == []
    assert _slot_dirs() == ["1"]


def test_disk_free_measures_the_nearest_existing_parent(tmp_path):
    free, where = slots.disk_free(tmp_path / "not" / "yet")
    assert free is not None and free > 0
    assert where
