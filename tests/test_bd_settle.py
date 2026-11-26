"""Decision 8 -- closing another session's issue on bd: reclaim first, never --force.

Two halves. The replay half answers with what bd 1.3.4 printed on an
isolated server board (2026-11-17 09:5x UTC), including the expired-lease
branch, which needs ``bd sql`` to age a lease and so cannot run on the
embedded board a test can build. The live half runs the real ``bd`` on an
embedded board in ``tmp_path`` for the live-claim branch -- the one that
matters, because there ``reclaim`` answers rc 0 and nothing is closed. It
is skipped (not failed) where ``bd`` is not installed; the round's report
states how many were skipped.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

from claude_launcher import bd_settle

REFUSAL = ('cannot close {id}: assignee is "worker-x", actor is "leader-y"; '
           'reclaim or use --force to override')


class Replay:
    """bd as measured. ``stale`` picks the branch the lease is on."""

    def __init__(self, issue_id, *, stale):
        self.id, self.stale = issue_id, stale
        self.assignee = "worker-x"
        self.status = "in_progress"
        self.argv = []

    def __call__(self, argv):
        self.argv.append(argv)
        verb = argv[0]
        if verb == "reclaim":
            if self.stale and self.assignee:
                self.assignee, self.status = None, "open"
                return 0, ("✓ Reclaimed 1 stale-lease issue(s):\n"
                           f"  {self.id} (was held by worker-x)\n"), ""
            return 0, "✓ No stale leases to reclaim in the filtered scope\n", ""
        if verb == "show":
            return 0, json.dumps([{"id": self.id, "status": self.status,
                                   "assignee": self.assignee}]), ""
        if verb == "close":
            if self.assignee and self.assignee != "leader-y":
                return 1, "", REFUSAL.format(id=self.id) + "\n"
            self.status = "closed"
            return 0, f"✓ Closed {self.id} — lease probe A: probe\n", ""
        raise AssertionError(argv)


def test_a_an_expired_lease_is_reclaimed_and_then_closes():
    bd = Replay("t-1", stale=True)
    r = bd_settle.settle_close(bd, "t-1", actor="leader-y", reason="done")
    assert (r.reclaim_rc, r.close_rc, r.closed) == (0, 0, True)
    assert r.holder_after_reclaim is None
    assert bd.status == "closed"


def test_b_a_live_claim_reclaims_nothing_and_stays_open():
    """The core case: reclaim answers rc 0 and the issue is NOT closed."""
    bd = Replay("t-2", stale=False)
    r = bd_settle.settle_close(bd, "t-2", actor="leader-y", reason="done")
    assert r.reclaim_rc == 0, "reclaim reports success on a live claim"
    assert r.close_rc == 1
    assert r.closed is False
    assert r.holder_after_reclaim == "worker-x"
    assert bd.status == "in_progress"


def test_c_a_live_claim_surfaces_bds_refusal_and_never_forces():
    bd = Replay("t-3", stale=False)
    r = bd_settle.settle_close(bd, "t-3", actor="leader-y", reason="done")
    assert REFUSAL.format(id="t-3") in r.message, "bd's own words come through"
    assert "alive" in r.message and "worker-x" in r.message
    assert all("--force" not in a and "-f" not in a for a in bd.argv)
    assert [a[0] for a in bd.argv] == ["reclaim", "show", "close"]


# --------------------------------------------------------------------------- #
# live: the real bd on an embedded board (skipped without bd)
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def bd_board(tmp_path_factory):
    if shutil.which("bd") is None:
        pytest.skip("bd is not installed here")
    from _bd_template import board_dir, copy_board

    # A copy of the run's one initialized board (``tests/_bd_template.py``):
    # ``bd init`` is 20 to 50 s on this machine.
    root = copy_board(tmp_path_factory, board_dir(tmp_path_factory, "bdboard"))
    env = {**os.environ, "BD_NON_INTERACTIVE": "1"}

    def run(argv):
        p = subprocess.run(["bd", *argv], cwd=root, env=env,
                           capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout, p.stderr

    return run


def _claimed(run):
    rc, out, err = run(["create", "live probe", "--json", "--actor", "leader-y"])
    assert rc == 0, err
    issue_id = json.loads(out)["id"]
    rc, _, err = run(["update", issue_id, "--claim", "--actor", "worker-x"])
    assert rc == 0, err
    return issue_id


def test_b_live_bd_reclaim_rc0_does_not_close_a_live_claim(bd_board):
    issue_id = _claimed(bd_board)
    r = bd_settle.settle_close(bd_board, issue_id, actor="leader-y", reason="x")
    assert r.reclaim_rc == 0
    assert r.close_rc != 0
    assert r.closed is False
    rc, out, _ = bd_board(["show", issue_id, "--json"])
    row = json.loads(out)
    row = row[0] if isinstance(row, list) else row
    assert (row["status"], row["assignee"]) == ("in_progress", "worker-x")


def test_c_live_bd_refusal_is_bds_own_text(bd_board):
    issue_id = _claimed(bd_board)
    r = bd_settle.settle_close(bd_board, issue_id, actor="leader-y", reason="x")
    assert f"cannot close {issue_id}" in r.message
    assert 'assignee is "worker-x"' in r.message
    assert "alive" in r.message
    assert all("--force" not in a for a in r.argv)
