"""claunch-9hb8z.1: the landing Router records the leader it found and, on
the next ask, checks the record instead of searching (the wide pass over every
mesh's leaders was the 56-144 s of ``GET /api/cflow2/landing-target``)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from claude_launcher.daemon import api, cflow2_triggers, landing_route
from claude_launcher.daemon.landing_route import Holder, Router
from claude_launcher.daemon.landing_route_cache import RouteCache


class _Member:
    def __init__(self, session, *roles):
        self.session = session
        self.roles = list(roles)


class _Mesh:
    def __init__(self, name, members):
        self.name = name
        self.members = {m.session: m for m in members}


class _Registry:
    def __init__(self, meshes):
        self.meshes = {m.name: m for m in meshes}

    def meshes_for_session(self, name):
        return [{"mesh": n} for n, m in sorted(self.meshes.items()) if name in m.members]

    def list(self):
        return [self.meshes[k] for k in sorted(self.meshes)]

    def get(self, name):
        return self.meshes[name]

    def is_local_member(self, mesh, member):
        return True


class _World:
    """A worker ``w`` alone in mesh ``own`` (no leader there) and leader
    ``s29`` in mesh ``claunch`` holding the repository's queue: every search
    goes through the wide pass, as on the shelter-zero-2 mesh."""

    def __init__(self, monkeypatch, tmp_path):
        self.repo_of = {"/lead": "/repo", "/other": "/elsewhere"}
        monkeypatch.setattr(landing_route.cflow_landing, "common_dir",
                            lambda c: "/repo" if c == "/w" else self.repo_of.get(c))
        self.sessions = {
            "w": SimpleNamespace(exited=False, held_at=None, created_at="2026-01-02",
                                 sdef=SimpleNamespace(parent=None)),
            "s29": SimpleNamespace(exited=False, held_at=None, created_at="2026-01-01",
                                   sdef=SimpleNamespace(parent=None)),
        }
        self.manager = SimpleNamespace(get=self._get)
        self.registry = _Registry([
            _Mesh("own", [_Member("w", "worker")]),
            _Mesh("claunch", [_Member("s29", "leader")]),
        ])
        #: session -> [(cwd, run, status)]
        self.runs = {"s29": [("/lead", "s29@main", "running")]}
        self.cache = RouteCache(lambda: tmp_path / "landing-route-cache.json")
        self.wide_calls = 0

    def _get(self, name):
        if name not in self.sessions:
            raise KeyError(name)
        return self.sessions[name]

    def holders(self, session, repo):
        out = []
        for cwd, run, status in self.runs.get(session, []):
            if status not in ("running", "waiting"):
                continue
            if repo is None or landing_route.cflow_landing.common_dir_cached(cwd) == repo:
                out.append(Holder(cwd, run, run.endswith("@main"), "v2"))
        return out

    def router(self, cache=None):
        r = Router(self.manager, self.registry, self.holders,
                   route_cache=self.cache if cache is None else cache)
        real = r.wide

        def counted(*a, **kw):
            self.wide_calls += 1
            return real(*a, **kw)

        r.wide = counted
        return r


@pytest.fixture
def world(monkeypatch, tmp_path):
    return _World(monkeypatch, tmp_path)


def _ask(world, relation="independent", cache=None):
    r = world.router(cache)
    return r.independent("/w", "w") if relation == "independent" else r.stacked("/w", "w")


@pytest.mark.parametrize("relation", ["independent", "stacked"])
def test_a_recorded_answer_is_used_without_the_wide_pass(world, relation):
    first = _ask(world, relation)
    assert first.owner == "s29" and not first.from_record
    assert world.wide_calls == 1
    second = _ask(world, relation)
    assert world.wide_calls == 1
    assert second.from_record
    assert (second.owner, second.holder, second.found_in, second.demoted, second.passed) == \
        (first.owner, first.holder, first.found_in, first.demoted, first.passed)


def test_relations_do_not_share_a_record(world):
    _ask(world, "independent")
    assert not _ask(world, "stacked").from_record
    assert world.wide_calls == 2


def _gone(world):
    del world.sessions["s29"]


def _exited(world):
    world.sessions["s29"].exited = True


def _run_done(world):
    world.runs["s29"] = [("/lead", "s29@main", "done")]


def _other_repo(world):
    landing_route.cflow_landing.clear_common_dir_cache()
    world.repo_of["/lead"] = "/elsewhere"


def _role_lost(world):
    world.registry.meshes["claunch"].members["s29"].roles = ["worker"]


@pytest.mark.parametrize("breaks", [_gone, _exited, _run_done, _other_repo, _role_lost])
def test_a_record_that_no_longer_holds_falls_back_and_is_deleted(world, breaks):
    _ask(world)
    breaks(world)
    found = _ask(world)
    assert world.wide_calls == 2
    assert found.holder is None and not found.from_record
    assert world.cache.keys() == []


def test_a_moved_holder_falls_back_and_rewrites_the_record(world):
    _ask(world)
    world.repo_of["/lead2"] = "/repo"
    world.runs["s29"] = [("/lead2", "s29@main", "running")]
    found = _ask(world)
    assert world.wide_calls == 2 and not found.from_record
    assert found.holder.cwd == "/lead2"
    again = _ask(world)
    assert again.from_record and again.holder.cwd == "/lead2"
    assert world.wide_calls == 2


def test_a_blind_search_keeps_the_record(world):
    _ask(world)
    _run_done(world)

    def broken():
        raise OSError("registry unreadable")

    world.registry.list = broken
    found = _ask(world)
    assert found.holder is None and found.undecidable
    assert len(world.cache.keys()) == 1


def test_a_leader_added_in_the_roster_invalidates_the_record(world):
    _ask(world)
    world.sessions["s1"] = SimpleNamespace(exited=False, held_at=None,
                                           created_at="2025-12-31",
                                           sdef=SimpleNamespace(parent=None))
    world.runs["s1"] = [("/lead", "s1@main", "running")]
    world.registry.meshes["third"] = _Mesh("third", [_Member("s1", "leader")])
    found = _ask(world)
    assert world.wide_calls == 2 and not found.from_record
    assert found.owner == "s1"  # activated first


def test_a_leader_recreated_under_the_same_name_invalidates_the_record(world):
    _ask(world)
    world.sessions["s29"].created_at = "2026-06-01"
    found = _ask(world)
    assert world.wide_calls == 2 and not found.from_record
    assert found.owner == "s29"


def test_a_first_pass_answer_is_not_recorded(world):
    """A leader in the worker's own mesh is found by the first pass, which
    runs every time; only the wide pass is recorded."""
    world.registry.meshes["own"].members["s29"] = _Member("s29", "leader")
    del world.registry.meshes["claunch"]
    found = _ask(world)
    assert found.owner == "s29" and found.found_in == "" and not found.from_record
    assert world.wide_calls == 0
    assert world.cache.keys() == []


def test_the_first_pass_wins_over_a_wide_record(world):
    """A sibling leader in the worker's own mesh whose queue stands up after
    the wide answer was recorded takes the request; the roster did not
    change, so only running the first pass first can see it."""
    world.sessions["s7"] = SimpleNamespace(exited=False, held_at=None,
                                           created_at="2026-02-01",
                                           sdef=SimpleNamespace(parent=None))
    world.registry.meshes["own"].members["s7"] = _Member("s7", "leader")
    world.runs["s7"] = [("/lead", "s7@main", "done")]
    first = _ask(world)
    assert first.owner == "s29" and first.found_in == "claunch"
    world.runs["s7"] = [("/lead", "s7@main", "running")]
    own = _ask(world)
    assert own.owner == "s7" and own.found_in == "" and not own.from_record
    assert world.wide_calls == 1
    assert len(world.cache.keys()) == 1  # the wide record stays
    world.runs["s7"] = [("/lead", "s7@main", "done")]
    back = _ask(world)
    assert back.owner == "s29" and back.from_record
    assert world.wide_calls == 1


def test_the_record_survives_a_reload(world, tmp_path):
    _ask(world)
    fresh = RouteCache(lambda: tmp_path / "landing-route-cache.json")
    found = _ask(world, cache=fresh)
    assert found.from_record and world.wide_calls == 1


def test_an_unreadable_record_file_is_an_empty_store(world, tmp_path):
    (tmp_path / "landing-route-cache.json").write_text("{not json", encoding="utf-8")
    found = _ask(world)
    assert found.owner == "s29" and not found.from_record


def test_push_and_probe_read_the_same_record(world, monkeypatch):
    """The probe writes the record; the push answers from it with the same
    target, and the other way round."""
    from claude_launcher.daemon import landing_route_cache

    monkeypatch.setattr(landing_route_cache, "DEFAULT", world.cache)
    monkeypatch.setattr(cflow2_triggers, "landing_holders",
                        lambda manager, cwds, **kw: world.holders)
    monkeypatch.setattr(cflow2_triggers, "landing_slots",
                        lambda manager, cwds, holders=None: None)
    pushed = []
    monkeypatch.setattr(cflow2_triggers, "push_v2",
                        lambda target, *a, **kw: (pushed.append(target) or True, "queued"))
    real_wide = Router.wide

    def counted(self, *a, **kw):
        world.wide_calls += 1
        return real_wide(self, *a, **kw)

    monkeypatch.setattr(Router, "wide", counted)

    doc = api._landing_target(world.manager, world.registry, ["/w"], "/w", "w@main",
                              "independent")
    assert doc["owner"] == "s29" and doc["from_record"] is False
    ok, _ = cflow2_triggers.push_landing(
        world.manager, world.registry, cwd="/w", session="w", target="leader",
        items=[{"issue": "claunch-x", "tip": "abc"}], cwds=["/w"])
    assert ok and pushed == [("/lead", "s29@main")]
    assert world.wide_calls == 1
    doc2 = api._landing_target(world.manager, world.registry, ["/w"], "/w", "w@main",
                               "independent")
    assert doc2["from_record"] is True
    assert (doc2["owner"], doc2["holder"]) == (doc["owner"], doc["holder"])
    assert world.wide_calls == 1


def test_a_deferred_answer_keeps_the_record(world):
    """A leader whose queue is between rounds is a deferred answer
    (Target.deferred); the record stays for the round that follows."""
    _ask(world)
    _run_done(world)
    r = world.router()
    r.slots = lambda name, repo: list(world.runs.get(name, []))
    found = r.independent("/w", "w")
    assert found.holder is None and found.deferred
    assert len(world.cache.keys()) == 1
    world.runs["s29"] = [("/lead", "s29@main", "running")]
    again = _ask(world)
    assert again.owner == "s29" and again.from_record


def test_a_record_naming_an_asked_leader_is_not_used(world):
    """A recorded leader the first pass already asked (``tried``) is not
    answered from the record."""
    _ask(world)
    r = world.router()
    key = ("/repo", "independent", ("own",))
    rec = world.cache.get(key)
    assert rec is not None
    assert r._from_record(rec, "w", "/repo", ["own"], set()) is not None
    assert r._from_record(rec, "w", "/repo", ["own"], {"s29"}) is None
