"""The responder lookup keeps its roster reading for a short TTL.

``responders.pool`` runs once per open gate and once per role group, and each
call was a daemon round trip that built the whole mesh answer -- 29,085,565 B
and 4-19 s on this fleet (claunch-9ou8p). The reading only ever feeds a
decision that is frozen into the run at ask time, so a reading a second or two
old is the same answer a fresh one gives. These pin three things: a repeat
inside the TTL does not ask again, a repeat outside it does, and the decision
is the same either way -- a cache that changed a pool would be a routing rule
nobody declared.
"""

from __future__ import annotations

from claude_launcher import store
from claude_launcher.cflow import responders

PICKER = {
    "meshes": [{
        "name": "team",
        "members": [
            {"handle": "me", "session": "dev1", "role": "worker",
             "roles": ["worker"], "local": True, "reachability": "idle"},
            {"handle": "boss", "session": "lead1", "role": "leader",
             "roles": ["leader"], "local": True, "reachability": "idle"},
        ],
        "member_links": [{"a": "me", "b": "boss", "enabled": True}],
        "link_strategy": {"name": "full", "whitelist": [], "blacklist": []},
    }],
}


class _Client:
    def __init__(self, doc):
        self.doc = doc
        self.asked = []

    def get(self, path, timeout=None):
        self.asked.append((path, timeout))
        return self.doc


def _pool(client):
    return responders.pool(session="dev1")


def test_the_roster_reading_is_reused_inside_the_ttl(home, monkeypatch):
    responders.forget_roster_cache()
    monkeypatch.setattr(responders, "_cache_ttl", lambda: 30.0)
    client = _Client(PICKER)
    monkeypatch.setattr(
        responders.daemon_client, "connect_with_diagnosis", lambda *a, **k: (client, "")
    )

    first = _pool(client)
    second = _pool(client)
    assert len(client.asked) == 1
    # The picker view is what is asked for, and the session rides in it.
    path, timeout = client.asked[0]
    assert path == "/api/mesh?view=picker&session=dev1"
    assert timeout == responders.CALL_TIMEOUT
    # Same decision either way: a cache that changed the pool would be a
    # routing rule nobody declared.
    assert first == second
    assert first.members and set(first.reachable) == set(second.reachable)


def test_the_reading_is_taken_again_after_the_ttl(home, monkeypatch):
    responders.forget_roster_cache()
    monkeypatch.setattr(responders, "_cache_ttl", lambda: 0.0)
    client = _Client(PICKER)
    monkeypatch.setattr(
        responders.daemon_client, "connect_with_diagnosis", lambda *a, **k: (client, "")
    )
    _pool(client)
    _pool(client)
    assert len(client.asked) == 2


def test_a_failed_read_is_never_kept(home, monkeypatch):
    """A daemon that was busy a moment ago is asked again, not remembered
    as unreachable -- the distinction this module exists to keep."""
    responders.forget_roster_cache()
    monkeypatch.setattr(responders, "_cache_ttl", lambda: 30.0)

    class _Broken(_Client):
        def get(self, path, timeout=None):
            self.asked.append((path, timeout))
            raise responders.daemon_client.DaemonClientError("no answer in 5s")

    client = _Broken(PICKER)
    monkeypatch.setattr(
        responders.daemon_client, "connect_with_diagnosis", lambda *a, **k: (client, "")
    )
    first = _pool(client)
    second = _pool(client)
    assert first.unreadable and second.unreadable
    assert len(client.asked) == 2


def test_each_session_gets_its_own_reading(home, monkeypatch):
    """The picker answer is the asking session's own edges, so a cache key
    without the session would hand one run another run's roster -- a valid
    pool for somebody else, which no test downstream could call wrong."""
    responders.forget_roster_cache()
    monkeypatch.setattr(responders, "_cache_ttl", lambda: 30.0)

    class _PerSession(_Client):
        def get(self, path, timeout=None):
            self.asked.append((path, timeout))
            me = path.rsplit("session=", 1)[-1]
            # Two members, so the assertion below can tell one session's
            # roster from the other's. ``Pool.members`` leaves the asking
            # session out (see ``test_the_pool_leaves_the_asking_session_out``),
            # so a one-member fixture would leave nothing to compare.
            return {
                "meshes": [{
                    "name": "team",
                    "members": [
                        {"handle": me, "session": me,
                         "role": "worker", "roles": ["worker"], "local": True},
                        {"handle": "peer-%s" % me, "session": "peer-%s" % me,
                         "role": "worker", "roles": ["worker"], "local": True},
                    ],
                    "member_links": [],
                    "link_strategy": {"name": "full", "whitelist": [],
                                      "blacklist": []},
                }],
            }

    client = _PerSession(PICKER)
    monkeypatch.setattr(
        responders.daemon_client, "connect_with_diagnosis", lambda *a, **k: (client, "")
    )
    first = responders.pool(session="dev1")
    second = responders.pool(session="dev2")
    assert len(client.asked) == 2
    assert first.me == "dev1" and second.me == "dev2"
    assert set(first.members) == {"peer-dev1"}
    assert set(second.members) == {"peer-dev2"}
    # The same session inside the TTL still reuses its own reading.
    responders.pool(session="dev1")
    assert len(client.asked) == 2


def test_the_pool_leaves_the_asking_session_out_of_members(home, monkeypatch):
    """``Pool.members`` is "every member except the asking session".

    Pinned on its own because a fixture that carries only the asker reads as
    an empty set, and a test that asserted ``{"dev1"}`` there was green on
    paper and red on the tree (claunch-9ou8p rework).
    """
    responders.forget_roster_cache()
    monkeypatch.setattr(responders, "_cache_ttl", lambda: 0.0)
    client = _Client(PICKER)
    monkeypatch.setattr(
        responders.daemon_client, "connect_with_diagnosis", lambda *a, **k: (client, "")
    )

    pool = responders.pool(session="dev1")
    assert pool.me == "me"
    assert set(pool.members) == {"boss"}
    assert "me" not in pool.members


def test_the_ttl_is_a_module_constant_not_a_setting(home):
    """It is a constant on purpose (claunch-9ou8p rework, parent decision).

    Nothing a person can see changes with this number, so there is no Settings
    card that could explain it -- and a ``daemon.`` key with no card is a
    setting this repo does not allow. Pinned both ways: the constant exists,
    and no daemon config key by that name came back.
    """
    assert responders.ROSTER_CACHE_TTL == 2.0
    assert responders._cache_ttl() == responders.ROSTER_CACHE_TTL
    assert "responder_cache_ttl" not in store.DAEMON_DEFAULTS
    assert "responder_cache_ttl" not in store.daemon_config()
