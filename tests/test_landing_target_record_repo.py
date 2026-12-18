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


def test_the_router_is_handed_the_record_worktree(repos, monkeypatch):
    """The refusal and the routing must measure the same checkout.

    ``push_landing`` reads the repository from ``cflow_landing.common_dir``
    of the checkout it is given, and picks the holder by it. Handed the
    session's slot directory it looked for a holder in the session's
    repository and dropped the round's (``takes landings for another
    repository``); the refusal above it, meanwhile, had already been fixed
    to measure the record's worktree. Measured as they really are: the cwd
    ``_push`` receives and the worktree the record names differ.
    """
    session, land = repos
    _patch_state(monkeypatch, {"data": {"landing": {"worktree": str(land)}}})
    seen = {}

    def fake_push_landing(manager, mesh, *, cwd, session, target, items, cwds, tid=None, origin=None):
        seen["cwd"] = cwd
        seen["origin"] = origin
        return True, "routed"

    monkeypatch.setattr(cflow2_triggers, "push_landing", fake_push_landing)
    ok, detail = cflow2_triggers._push(
        None, str(session), "w1", {"to": "parent:landing"}, True, [str(session)],
        lambda c, s: _facts(session), scope="w1")

    assert ok and detail == "routed"
    assert seen["cwd"] == str(land)
    assert seen["origin"] == (str(session), "w1")


def test_a_run_without_a_record_still_routes_from_its_own_checkout(tmp_path, monkeypatch):
    """No record keeps the old answer: the checkout the push arrived with."""
    session = _repo(tmp_path / "session", branch="feature")
    _patch_state(monkeypatch, {"data": {}})
    seen = {}

    def fake_push_landing(manager, mesh, *, cwd, session, target, items, cwds, tid=None, origin=None):
        seen["cwd"] = cwd
        seen["origin"] = origin
        return True, "routed"

    monkeypatch.setattr(cflow2_triggers, "push_landing", fake_push_landing)
    ok, _detail = cflow2_triggers._push(
        None, str(session), "w1", {"to": "parent:landing"}, True, [str(session)],
        lambda c, s: _facts(session), scope="w1")

    assert ok
    assert seen["cwd"] == str(session)
    assert seen["origin"] == (str(session), "w1")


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


# --------------------------------------------------------------------------- #
# The record has two fields, and they must agree (gds6-9wwj).
#
# ``worktree`` says which checkout to measure, ``repo`` which repository it is.
# Believed on the strength of the directory alone, a record could point the
# probe and the push at a directory of some *other* repository -- the same
# wrong-repository answer the record was introduced to fix, one level up. The
# two are compared by remote-URL slug, as ``gates/landed_check`` does; when
# the comparison cannot decide (no ``repo``, a checkout whose remotes name no
# repository) the old answer stands.
# --------------------------------------------------------------------------- #

CLAUDE_REPO = "github.ncsoft.com/RnIAgentDev/claunch"
GDS6_REPO = "github.ncsoft.com/RnIAgentDev/gds6"


def _remote(path, url):
    _git(path, "remote", "add", "origin", url)


def _record(worktree, repo):
    return {"data": {"landing": {"worktree": str(worktree), "repo": repo}}}


def test_a_record_of_the_worktrees_own_repository_is_measured(repos, monkeypatch):
    """Both consumers take the worktree when the two fields agree."""
    _session, land = repos
    _remote(land, "git@github.ncsoft.com:RnIAgentDev/claunch.git")
    _patch_state(monkeypatch, _record(land, CLAUDE_REPO))

    assert cflow2_triggers.landing_checkout("/session", "w1") == str(land)
    assert api._measured_checkout("/session", "w1") == str(land)


def test_a_record_pointing_at_another_repository_is_ignored(repos, monkeypatch):
    """A worktree of another repository is not this record's checkout: the
    push reads nothing and the probe keeps the slot's directory."""
    _session, land = repos
    _remote(land, "git@github.ncsoft.com:RnIAgentDev/gds6.git")
    _patch_state(monkeypatch, _record(land, CLAUDE_REPO))

    assert cflow2_triggers.landing_checkout("/session", "w1") == ""
    assert api._measured_checkout("/session", "w1") == "/session"


def test_a_record_without_the_host_is_the_worktrees_own_repository(repos, monkeypatch):
    """claunch-qyl62: ``owner/repo`` (no host) names the worktree's
    ``host/owner/repo``; another owner is still another repository."""
    _session, land = repos
    _remote(land, "git@github.ncsoft.com:RnIAgentDev/claunch.git")
    _patch_state(monkeypatch, _record(land, "RnIAgentDev/claunch"))
    assert cflow2_triggers.landing_checkout("/session", "w1") == str(land)

    _patch_state(monkeypatch, _record(land, "fork/claunch"))
    assert cflow2_triggers.landing_checkout("/session", "w1") == ""


def test_an_undecidable_record_keeps_the_old_answer(repos, monkeypatch):
    """No remote on the worktree, and no ``repo`` in the record, are both
    "cannot tell" -- not "another repository". The path is used as before.

    The second half carries a remote on purpose. A record with no ``repo``
    is the shape local landings write by default (``repo: null`` plus a
    worktree that has one), and there the answer must not be decided by the
    slug comparison at all: without that, ``""`` matches no slug and the
    record -- with no repository to disagree with -- would be discarded,
    which is the mis-measurement gds6-zvwm.3.3.1.1 fixed. The first half's
    worktree has no remote, so it cannot pin that branch.
    """
    _session, land = repos

    _patch_state(monkeypatch, _record(land, CLAUDE_REPO))
    assert cflow2_triggers.landing_checkout("/session", "w1") == str(land)

    _remote(land, "git@github.ncsoft.com:RnIAgentDev/claunch.git")
    _patch_state(monkeypatch, _record(land, ""))
    assert cflow2_triggers.landing_checkout("/session", "w1") == str(land)
    assert api._measured_checkout("/session", "w1") == str(land)


# --------------------------------------------------------------------------- #
# A record without a ``worktree`` reads the branch-setup one (gds6-bjqm.1).
#
# ``data.landing.worktree`` is written by a workflow step that a run whose IR
# was snapshotted earlier never executes: its record has ``repo`` and no
# ``worktree``. ``landing_checkout`` then answered "" and the routing fell
# back to the session's own checkout -- the very mis-measurement the record
# was introduced to stop -- and called a branch that was never pushed
# "already contained in master". ``result['branch-setup']`` is the run's
# other statement of where the branch lives, and is read only when the
# record's own ``worktree`` cannot be.
# --------------------------------------------------------------------------- #


def _setup_state(repo="", landing_worktree=None, setup_worktree=None):
    """A run state with a landing record and/or a ``branch-setup`` result."""
    landing = {}
    if landing_worktree is not None:
        landing["worktree"] = str(landing_worktree)
    if repo:
        landing["repo"] = repo
    state = {"data": {"landing": landing}}
    if setup_worktree is not None:
        state["result"] = {"branch-setup": {
            "outcome": "ok",
            "value": {"worktree": str(setup_worktree), "branch": "w1-gist"}}}
    return state


def test_a_record_without_a_worktree_reads_the_branch_setup_checkout(repos, monkeypatch):
    """The shape of gds6-bjqm.1: the record names the repository but not the
    checkout, so both consumers read the worktree ``branch-setup`` reported
    instead of the session's own directory."""
    _session, land = repos
    _remote(land, "git@github.ncsoft.com:RnIAgentDev/claunch.git")
    _patch_state(monkeypatch, _setup_state(repo=CLAUDE_REPO,
                                           setup_worktree=land))

    assert cflow2_triggers.landing_checkout("/session", "w1") == str(land)
    assert api._measured_checkout("/session", "w1") == str(land)


def test_the_branch_setup_checkout_is_held_to_the_records_repository(repos, monkeypatch):
    """The fallback is not a way around the two-field check: a branch-setup
    worktree of another repository is discarded, as the record's own would
    be, and the old answer stands."""
    _session, land = repos
    _remote(land, "git@github.ncsoft.com:RnIAgentDev/gds6.git")
    _patch_state(monkeypatch, _setup_state(repo=CLAUDE_REPO,
                                           setup_worktree=land))

    assert cflow2_triggers.landing_checkout("/session", "w1") == ""
    assert api._measured_checkout("/session", "w1") == "/session"


def test_a_recorded_worktree_still_wins_over_the_branch_setup_one(repos, tmp_path, monkeypatch):
    """The same-repository path is unchanged: when the record carries its own
    usable ``worktree``, the branch-setup value is not consulted, even if it
    names a different (also usable) checkout."""
    _session, land = repos
    other = tmp_path / "other"
    other.mkdir()
    _remote(land, "git@github.ncsoft.com:RnIAgentDev/claunch.git")
    _patch_state(monkeypatch, _setup_state(repo="",
                                           landing_worktree=land,
                                           setup_worktree=other))

    assert cflow2_triggers.landing_checkout("/session", "w1") == str(land)


def test_a_removed_recorded_worktree_falls_back_to_branch_setup(repos, tmp_path, monkeypatch):
    """A record whose worktree is gone is not a dead end when the run still
    says where ``branch-setup`` cut it; only a run with neither keeps the
    slot's directory."""
    _session, land = repos
    _patch_state(monkeypatch, _setup_state(repo="",
                                           landing_worktree=tmp_path / "gone",
                                           setup_worktree=land))

    assert cflow2_triggers.landing_checkout("/session", "w1") == str(land)
