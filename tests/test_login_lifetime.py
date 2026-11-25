"""How long a browser login to the daemon lasts (claunch-vagw7).

``daemon.web_login_lifetime_days`` decides it. 0 (the default) keeps what the
daemon always did: a browser-session cookie with no ``Max-Age``, valid until
the browser forgets it or the daemon restarts. A positive number puts that
many days on the cookie and makes the daemon refuse it once it is older than
that -- a daemon that stays up for weeks must not honour a login it handed
out weeks ago.

The same answer is published on ``/api/health``, the one route a browser can
read before it has logged in, because the login screen is what shows the rule
to the person pasting the token.
"""

from __future__ import annotations

import asyncio
import math
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import store
from claude_launcher.daemon import login_sessions
from claude_launcher.daemon.api import build_app, cookie_name
from claude_launcher.daemon.manager import SessionManager

from _api_fast_disk import api_fast_disk  # noqa: F401

pytestmark = pytest.mark.usefixtures("api_fast_disk")

BEARER = {"Authorization": "Bearer sekrit"}


def _with_client(body):
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await body(client, app)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def _set_days(value) -> None:
    store.set_daemon_field(login_sessions.LIFETIME_KEY, value)
    login_sessions.forget_memo()


@pytest.fixture(autouse=True)
def _fresh_memo(home):
    """The module memoizes the setting for two seconds; every test starts
    from a clean read so one test's value never leaks into the next."""
    login_sessions.forget_memo()
    yield
    login_sessions.forget_memo()


# --------------------------------------------------------------------------- #
# the setting and the policy


def test_the_default_is_no_expiry(home):
    """The daemon's behaviour before this setting existed, kept as the
    default: nobody who upgrades starts being logged out."""
    assert store.DAEMON_DEFAULTS[login_sessions.LIFETIME_KEY] == 0.0
    assert login_sessions.policy() == {
        "days": 0.0, "max_age": None, "setting": "web_login_lifetime_days",
    }


def test_a_period_turns_into_a_cookie_lifetime(home):
    _set_days(7.0)
    assert login_sessions.policy()["days"] == 7.0
    assert login_sessions.policy()["max_age"] == 7 * 86400


@pytest.mark.parametrize("raw,expected", [
    (None, 0.0), ("", 0.0), ("seven", 0.0), (-3, 0.0), (float("nan"), 0.0),
    (float("inf"), 0.0), (1, 1.0), (1.5, 1.5), ("30", 30.0),
])
def test_an_unusable_value_reads_as_no_expiry(raw, expected):
    """A hand-edited file can hold anything; a login must still work."""
    assert login_sessions.lifetime_days({login_sessions.LIFETIME_KEY: raw}) == expected


def test_cookie_lifetime_seconds(home):
    assert login_sessions.cookie_lifetime(0) is None
    assert login_sessions.cookie_lifetime(-1) is None
    assert login_sessions.cookie_lifetime(1) == 86400
    assert login_sessions.cookie_lifetime(30) == 30 * 86400


# --------------------------------------------------------------------------- #
# the registry


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_a_login_older_than_the_period_is_refused(home):
    clock = Clock()
    reg = login_sessions.LoginSessions(clock=clock)
    reg.add("a")
    assert reg.alive("a", days=7)
    clock.now += 7 * 86400 - 1
    assert reg.alive("a", days=7)
    clock.now += 1
    assert not reg.alive("a", days=7)
    # Dropped on the way out, not merely hidden.
    assert "a" not in reg


def test_without_a_period_a_login_never_ages_out(home):
    clock = Clock()
    reg = login_sessions.LoginSessions(clock=clock)
    reg.add("a")
    clock.now += 10 * 365 * 86400
    assert "a" in reg
    assert len(reg) == 1


def test_an_unknown_or_empty_id_is_not_a_login(home):
    reg = login_sessions.LoginSessions()
    assert "" not in reg
    assert None not in reg
    assert "never-minted" not in reg


def test_pruning_drops_only_expired_ids(home):
    clock = Clock()
    reg = login_sessions.LoginSessions(clock=clock)
    reg.add("old")
    clock.now += 2 * 86400
    reg.add("new")
    assert set(reg.ids()) == {"old", "new"}   # no period: nothing pruned
    _set_days(7.0)
    assert set(reg.ids()) == {"old", "new"}
    clock.now += 6 * 86400                     # "old" is 8 days old now
    assert set(reg.ids()) == {"new"}


# --------------------------------------------------------------------------- #
# the wire


def test_health_publishes_the_rule_without_a_credential(home):
    """The login screen has no cookie yet, so /api/health is the one place
    it can learn the rule."""
    _set_days(7.0)

    async def body(client, app):
        resp = await client.get("/api/health")
        assert resp.status == 200
        data = await resp.json()
        assert data["login"] == {"days": 7.0, "max_age": 604800,
                                 "setting": "web_login_lifetime_days"}

    _with_client(body)


def test_login_sets_the_cookie_and_reports_the_rule(home):
    _set_days(30.0)

    async def body(client, app):
        resp = await client.post("/api/auth/session", json={"token": "sekrit"})
        assert resp.status == 200
        data = await resp.json()
        assert data["login"]["days"] == 30.0 and data["login"]["max_age"] == 30 * 86400
        cookie = resp.cookies[cookie_name("sekrit")]
        assert cookie["max-age"] == str(30 * 86400)

    _with_client(body)


def test_no_expiry_sends_a_browser_session_cookie(home):
    """The default must stay exactly what the daemon sent before: no
    Max-Age, so the cookie dies with the browser session."""
    store.set_daemon_field(login_sessions.LIFETIME_KEY, None)
    login_sessions.forget_memo()

    async def body(client, app):
        resp = await client.post("/api/auth/session", json={"token": "sekrit"})
        assert resp.status == 200
        cookie = resp.cookies[cookie_name("sekrit")]
        assert not cookie["max-age"], "a session cookie carries no Max-Age"
        assert (await resp.json())["login"]["max_age"] is None

    _with_client(body)


def test_an_expired_login_is_refused_like_a_stale_one(home):
    """The daemon checks the age itself, so a browser that keeps the cookie
    past its Max-Age (a clock change, a store that ignores Max-Age) gets the
    same 401 and the same token prompt as a cookie from before a restart."""
    clock = Clock()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        app["cookie_sessions"].clock = clock
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            _set_days(7.0)
            resp = await client.post("/api/auth/session", json={"token": "sekrit"})
            assert resp.status == 200
            assert (await client.get("/api/sessions")).status == 200
            clock.now += 7 * 86400 + 1
            assert (await client.get("/api/sessions")).status == 401
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_period_is_read_live(home):
    """A value saved while the daemon runs applies without a restart: the
    next login is minted under it, and the requests after that enforce it."""
    _set_days(1.0)

    async def body(client, app):
        first = await client.get("/api/health")
        assert (await first.json())["login"]["max_age"] == 86400
        _set_days(90.0)
        second = await client.get("/api/health")
        assert (await second.json())["login"]["max_age"] == 90 * 86400

    _with_client(body)


# --------------------------------------------------------------------------- #
# GET/PUT /api/login-lifetime


def test_get_answers_the_value_default_and_choices(home):
    async def body(client, app):
        resp = await client.get("/api/login-lifetime", headers=BEARER)
        assert resp.status == 200
        data = await resp.json()
        assert data["days"] == 0.0 and data["default"] == 0.0
        assert data["choices"] == [0.0, 1.0, 7.0, 30.0, 90.0]
        assert data["policy"]["max_age"] is None
        assert data["setting"] == "web_login_lifetime_days"

    _with_client(body)


def test_put_saves_and_answers_the_new_state(home):
    async def body(client, app):
        resp = await client.put("/api/login-lifetime", json={"days": 7},
                                headers=BEARER)
        assert resp.status == 200
        data = await resp.json()
        assert data["days"] == 7.0 and data["policy"]["max_age"] == 604800
        assert store.daemon_config()[login_sessions.LIFETIME_KEY] == 7.0
        # And the login screen's answer moved with it.
        assert (await (await client.get("/api/health")).json())["login"]["days"] == 7.0

    _with_client(body)


def test_put_null_restores_the_default(home):
    async def body(client, app):
        await client.put("/api/login-lifetime", json={"days": 30}, headers=BEARER)
        resp = await client.put("/api/login-lifetime", json={"days": None},
                                headers=BEARER)
        assert resp.status == 200
        assert (await resp.json())["days"] == 0.0
        assert login_sessions.LIFETIME_KEY not in (store.load().get("daemon") or {})

    _with_client(body)


@pytest.mark.parametrize("payload", [
    {}, {"days": "7"}, {"days": True}, {"days": -1}, {"days": math.inf},
    {"days": 10 ** 9},
])
def test_put_refuses_what_it_cannot_honour(home, payload):
    async def body(client, app):
        resp = await client.put("/api/login-lifetime", json=payload, headers=BEARER)
        assert resp.status == 400, await resp.text()
        assert store.daemon_config()[login_sessions.LIFETIME_KEY] == 0.0

    _with_client(body)


def test_writing_the_setting_needs_the_daemon_token(home):
    async def body(client, app):
        resp = await client.put("/api/login-lifetime", json={"days": 7})
        assert resp.status == 401

    _with_client(body)
