"""Which sessions a checkout on the Worktrees page carries, and what finding
them costs (daemon/worktree_inventory.py, claunch-lrt95.24).

A session belongs to a checkout when its directory is the checkout or below
it. The live fleet holds 11,697 session records and 1,544 checkouts; testing
every session against every checkout made one ``GET /api/worktrees`` 42 s.
These tests run without git: the repository readings ``list_repo`` takes from
git are replaced with fixed answers, so only the join is exercised.
"""

from __future__ import annotations

import os

from claude_launcher.daemon import worktree_inventory as inv


def _brute(paths, sessions):
    """The join by its definition: every session tested against each path."""
    return {
        p: [s for s in sessions if s.get("cwd") and inv.inside(s["cwd"], p)]
        for p in paths
    }


def _fleet(base, checkouts, per):
    paths = [os.path.join(base, f"wt{i}") for i in range(checkouts)]
    sessions = []
    for i, path in enumerate(paths):
        for j in range(per):
            # In the checkout, below it, and beside it with a name that
            # shares its prefix (wt1 vs wt10).
            cwd = [path, os.path.join(path, "sub", f"d{j}"), path + "0x"][j % 3]
            sessions.append({"name": f"s{i}-{j}", "cwd": cwd,
                             "category": "archived" if j % 2 else "current",
                             "created_at": f"2026-12-07T00:{j % 60:02d}:00"})
    sessions.append({"name": "nowhere", "cwd": "", "category": "current"})
    sessions.append({"name": "base", "cwd": base, "category": "current"})
    return paths, sessions


def _stub_repo(monkeypatch, root, paths):
    monkeypatch.setattr(inv, "trunk", lambda r: "master")
    monkeypatch.setattr(inv, "_ahead_behind", lambda r, b: {})
    monkeypatch.setattr(inv, "_merged_set", lambda r, b: set())
    monkeypatch.setattr(inv, "_porcelain", lambda r: [
        {"worktree": p, "HEAD": "0" * 40, "branch": f"refs/heads/b{i}"}
        for i, p in enumerate(paths)
    ])
    monkeypatch.setattr(inv, "default_bases", lambda r: [os.path.dirname(paths[0])])
    monkeypatch.setattr(inv.worktree_mod, "worktrees_dir",
                        lambda r: inv.Path(os.path.dirname(paths[0])))
    monkeypatch.setattr(inv.worktree_mod, "created_mode", lambda p: "")
    monkeypatch.setattr(inv.worktree_mod, "creation_mode", lambda r: {})


def test_each_checkout_carries_the_sessions_inside_it_in_record_order(tmp_path):
    paths, sessions = _fleet(str(tmp_path / "wts"), 12, 7)
    nested = os.path.join(paths[1], "sub")  # a directory that is not a checkout
    want = _brute(paths + [nested, str(tmp_path)], sessions)
    index = inv._SessionsByPath(sessions)
    for path, expected in want.items():
        assert index.inside(path) == expected, path
    # The prefix sibling is not inside: wt1 does not take wt10's sessions.
    assert all(s["cwd"] != paths[10] for s in index.inside(paths[1]))


def test_list_repo_joins_the_same_sessions_as_the_definition(tmp_path, monkeypatch):
    root = str(tmp_path)
    paths, sessions = _fleet(str(tmp_path / "wts"), 15, 6)
    _stub_repo(monkeypatch, root, paths)
    listed = {w["path"]: w for w in inv.list_repo(root, sessions)["worktrees"]}
    want = _brute(paths, sessions)
    for path in paths:
        expected = sorted(want[path], key=lambda s: s.get("created_at") or "")
        assert listed[os.path.abspath(path)]["sessions"] == expected
        assert listed[os.path.abspath(path)]["state"] == inv._state(expected)


def test_the_join_does_not_compare_every_session_with_every_checkout(
        tmp_path, monkeypatch):
    """The cost the live read paid: checkouts x sessions path comparisons.

    Counted on the path normalisation every comparison goes through. The
    join normalises each session's directory once and each checkout's once,
    so the count grows with checkouts + sessions; the pairwise test grows
    with their product (60 checkouts x 1,202 sessions: 145,681 calls before
    claunch-lrt95.24, against a bound of 7,212).
    """
    root = str(tmp_path)
    paths, sessions = _fleet(str(tmp_path / "wts"), 60, 20)
    _stub_repo(monkeypatch, root, paths)
    calls = {"n": 0}
    real = inv._key

    def counting(path):
        calls["n"] += 1
        return real(path)

    monkeypatch.setattr(inv, "_key", counting)
    inv.list_repo(root, sessions)
    pairs = len(paths) * len(sessions)
    assert calls["n"] < pairs // 10, (calls["n"], pairs)
