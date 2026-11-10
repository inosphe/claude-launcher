"""The landing record's repository is what the target probe and the landing
push measure (gds6-zvwm.3.3.1.1).

A worker can run its round in another repository's worktree: the session's
own checkout sits in repository A, the branch it wants to land lives in
repository B's worktree. Both the probe (``claunch gate landing-target``)
and the enqueue-landing push used to read the session's directory -- A --
and answered about a branch that was never pushed: A's trunk already held
the tip it measured, so the request was refused as "already contained in
master: nothing to land" while the round's real tip sat unmerged in B.

The run's landing record (``data.landing.worktree``, written by
``branch-setup``) is the run's own statement about the checkout it lands
from. These tests pin the two consumers to it, and pin the fallbacks: a run
with no record, and a record whose worktree is gone, keep measuring what
they measured before.
"""

from __future__ import annotations

import asyncio
import subprocess
import time

import pytest

from claude_launcher.daemon import api, cflow2_triggers

AUTH = {"Authorization": "Bearer sekrit"}


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def _repo(path, branch="master"):
    path.mkdir()
    _git(path, "init", "-q", "-b", "master")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "t")
    (path / "a.txt").write_text("a\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "one")
    if branch != "master":
        _git(path, "checkout", "-q", "-b", branch)
        (path / "b.txt").write_text("b\n", encoding="utf-8")
        _git(path, "add", "-A")
        _git(path, "commit", "-q", "-m", "two")
    return path


@pytest.fixture
def repos(tmp_path):
    """The session's repository (on its trunk) and the round's landing
    repository (a ``feature`` branch with a commit of its own)."""
    session = _repo(tmp_path / "session")
    land = _repo(tmp_path / "land", branch="feature")
    return session, land


class _Store:
    def __init__(self, state):
        self._state = state

    def load_state(self):
        return self._state


def _patch_state(monkeypatch, state):
    monkeypatch.setattr(api.cflow2_store, "RunStore",
                        lambda cwd, scope: _Store(state))


def _facts(session, land=None):
    """What the push measures for a session sitting on its own trunk."""
    return {"head": _git(session, "rev-parse", "HEAD"),
            "branch": _git(session, "rev-parse", "--abbrev-ref", "HEAD"),
            "in_review": ["c-1"], "session": "w1", "checkout": str(session)}


def test_the_record_worktree_is_what_the_probe_measures(tmp_path, monkeypatch):
    land = tmp_path / "land"
    land.mkdir()
    _patch_state(monkeypatch, {"data": {"landing": {"worktree": str(land)}}})
    assert api._measured_checkout("/session", "w1") == str(land)


def test_no_record_keeps_the_slots_directory(tmp_path, monkeypatch):
    _patch_state(monkeypatch, {"data": {}})
    assert api._measured_checkout("/session", "w1") == "/session"


def test_a_worktree_since_removed_keeps_the_slots_directory(tmp_path, monkeypatch):
    """A stale record is not allowed to turn a definite answer into an
    undecidable walk."""
    _patch_state(monkeypatch, {"data": {"landing": {
        "worktree": str(tmp_path / "gone")}}})
    assert api._measured_checkout("/session", "w1") == "/session"


def test_the_push_reads_the_record_worktree(tmp_path, monkeypatch):
    land = tmp_path / "land"
    land.mkdir()
    _patch_state(monkeypatch, {"data": {"landing": {"worktree": str(land)}}})
    assert cflow2_triggers.landing_checkout("/session", "w1") == str(land)


def test_the_push_without_a_record_reads_nothing(tmp_path, monkeypatch):
    _patch_state(monkeypatch, {"data": {}})
    assert cflow2_triggers.landing_checkout("/session", "w1") == ""


def test_the_refusal_is_no_longer_about_the_sessions_own_trunk(repos):
    """The shape measured on 2026-11-10: the session checkout is on its trunk,
    the round's feature branch lives in the other repository. Measured in the
    session, the request is refused outright; measured in the record's
    worktree, the same request is a normal one."""
    session, land = repos
    facts = _facts(session)
    assert "integration branch" in cflow2_triggers.landing_refusal(facts)

    measured = cflow2_triggers.facts_in(str(land), facts, "w1")
    assert measured["checkout"] == str(land)
    assert measured["branch"] == "feature"
    assert measured["head"] == _git(land, "rev-parse", "HEAD")
    assert cflow2_triggers.landing_refusal(measured) is None


def test_a_tip_already_in_the_records_trunk_names_that_checkout(repos):
    """The refusal is computed against the record repository's trunk -- not
    the session's -- and says which checkout it measured."""
    session, land = repos
    _git(land, "reset", "-q", "--hard", "master")
    facts = cflow2_triggers.facts_in(str(land), _facts(session), "w1")
    refused = cflow2_triggers.landing_refusal(facts)
    assert "already contained in master" in refused
    assert str(land) in refused
    assert str(session) not in refused


def test_the_endpoint_reports_what_it_measured(tmp_path, monkeypatch):
    """The probe's answer carries the checkout it measured, so a reader can
    tell "nobody takes this in B" from "nobody takes this in A"."""
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    land = tmp_path / "land"
    land.mkdir()
    _patch_state(monkeypatch, {"data": {"landing": {"worktree": str(land)}}})

    from aiohttp.test_utils import TestClient, TestServer

    async def run():
        app = build_app(SessionManager(idle_threshold=0.5, scrollback=200,
                                       restore_default=True),
                        "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.get(
                "/api/cflow2/landing-target?cwd=/session&scope=w1"
                "&relation=independent", headers=AUTH)
            assert resp.status == 200
            doc = await resp.json()
            assert doc["measured"] == str(land)
        finally:
            await client.close()

    asyncio.run(run())
