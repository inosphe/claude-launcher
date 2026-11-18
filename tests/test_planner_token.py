"""The planner machine token a daemon stores for itself (claunch-vmll8).

P1 precedence: CLAUNCH_PLANNER_TOKEN > CLAUNCH_PLANNER_TOKEN_FILE > the
   value stored in <daemon dir>/secrets/planner-token, in planner_http's
   auth_headers and in the settings state
P2 the stored file is 0600 in a 0700 directory, under the active daemon
   instance's directory (named instances keep their own)
P3 masking: no answer of the module or the API carries the token
P4 refusals (dypt-1): empty, whitespace, line breaks, non-ASCII -- nothing
   written; a stored file that is empty or holds whitespace is a TokenError
P5 the settings API: GET answers the masked state; PUT/DELETE work from the
   dashboard (login cookie) and are 403 for a bearer-token caller
P6 a planner request carries the stored token as Authorization: Bearer
"""

from __future__ import annotations

import asyncio
import os
import stat
import time
import urllib.request

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import planner_http, planner_token
from claude_launcher.daemon import paths
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

TOKEN = "gds6-machine-token-for-tests-0123456789abcdef"
OTHER = "env-token-ABCDEFGHIJKLMNOPQRSTUVWXYZ"
FILE_TOKEN = "file-token-zyxwvutsrqponmlkjihgfedcba"
BEARER = {"Authorization": "Bearer sekrit"}


@pytest.fixture(autouse=True)
def _no_token_env(monkeypatch):
    monkeypatch.delenv(planner_token.TOKEN_ENV, raising=False)
    monkeypatch.delenv(planner_token.TOKEN_FILE_ENV, raising=False)


# P1 -------------------------------------------------------------------------

def test_no_source_means_no_header(home):
    assert planner_http.auth_headers() == {}
    assert planner_token.state()["winner"] == ""


def test_stored_value_is_used_when_no_env_is_set(home):
    planner_token.save(TOKEN)
    assert planner_http.auth_headers() == {"authorization": f"Bearer {TOKEN}"}
    assert planner_token.resolve() == (TOKEN, "stored")
    assert planner_token.state()["winner"] == "stored"


def test_token_file_env_wins_over_the_stored_value(home, tmp_path, monkeypatch):
    planner_token.save(TOKEN)
    f = tmp_path / "tok"
    f.write_text(FILE_TOKEN + "\n")
    monkeypatch.setenv(planner_token.TOKEN_FILE_ENV, str(f))
    assert planner_http.auth_headers() == {"authorization": f"Bearer {FILE_TOKEN}"}
    assert planner_token.state()["winner"] == "file_env"


def test_token_env_wins_over_both(home, tmp_path, monkeypatch):
    planner_token.save(TOKEN)
    f = tmp_path / "tok"
    f.write_text(FILE_TOKEN)
    monkeypatch.setenv(planner_token.TOKEN_FILE_ENV, str(f))
    monkeypatch.setenv(planner_token.TOKEN_ENV, OTHER)
    assert planner_http.auth_headers() == {"authorization": f"Bearer {OTHER}"}
    st = planner_token.state()
    assert st["winner"] == "env"
    assert all(st["sources"][k]["set"] for k in ("env", "file_env", "stored"))


def test_a_higher_source_shadows_a_broken_stored_file(home, monkeypatch):
    path = planner_token.stored_path()
    path.parent.mkdir(parents=True)
    path.write_text("two words\n")
    monkeypatch.setenv(planner_token.TOKEN_ENV, OTHER)
    assert planner_http.auth_headers() == {"authorization": f"Bearer {OTHER}"}


def test_explicit_environ_ignores_the_process_env(home, monkeypatch):
    planner_token.save(TOKEN)
    monkeypatch.setenv(planner_token.TOKEN_ENV, OTHER)
    assert planner_http.auth_headers({}) == {"authorization": f"Bearer {TOKEN}"}


# P2 -------------------------------------------------------------------------

def test_stored_file_is_0600_in_a_0700_directory_in_the_daemon_dir(home):
    path = planner_token.save(TOKEN)
    assert path == paths.daemon_dir() / "secrets" / "planner-token"
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert planner_token.state()["sources"]["stored"]["mode"] == "0600"
    assert path.read_text() == TOKEN + "\n"
    assert not [p for p in path.parent.iterdir() if p.name != "planner-token"]


def test_overwrite_keeps_0600(home):
    path = planner_token.save(TOKEN)
    if os.name == "posix":
        os.chmod(path, 0o644)
    planner_token.save(OTHER)
    assert planner_token.read_stored() == OTHER
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_each_named_instance_keeps_its_own_token(home, monkeypatch):
    planner_token.save(TOKEN)
    monkeypatch.setenv(paths.INSTANCE_ENV, "work")
    assert planner_token.stored_path() == paths.base_home() / "daemons" / "work" / "secrets" / "planner-token"
    assert planner_http.auth_headers() == {}
    planner_token.save(OTHER)
    assert planner_http.auth_headers() == {"authorization": f"Bearer {OTHER}"}
    monkeypatch.delenv(paths.INSTANCE_ENV)
    assert planner_http.auth_headers() == {"authorization": f"Bearer {TOKEN}"}


def test_clear_removes_only_the_stored_file(home):
    assert planner_token.clear() is False
    planner_token.save(TOKEN)
    assert planner_token.clear() is True
    assert not planner_token.stored_path().exists()
    assert planner_http.auth_headers() == {}


# P3 -------------------------------------------------------------------------

def test_mask_never_shows_more_than_the_last_four(home):
    assert planner_token.mask("") == ""
    assert TOKEN not in planner_token.mask(TOKEN)
    assert planner_token.mask(TOKEN).startswith("••••" + TOKEN[-4:])
    assert "short" not in planner_token.mask("shorttoken")
    planner_token.save(TOKEN)
    assert TOKEN not in repr(planner_token.state())


# P4 -------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["", "   ", "a b", "line1\nline2", "tab\there", "tök€n"])
def test_save_refuses_what_dypt1_refuses_and_writes_nothing(home, bad):
    with pytest.raises(planner_token.TokenError):
        planner_token.save(bad)
    assert not planner_token.stored_path().exists()


def test_save_trims_surrounding_whitespace(home):
    planner_token.save(f"  {TOKEN}\n")
    assert planner_token.read_stored() == TOKEN


@pytest.mark.parametrize("content", ["", "\n", "two words", "a\nb"])
def test_a_broken_stored_file_is_a_token_error(home, content):
    path = planner_token.stored_path()
    path.parent.mkdir(parents=True)
    path.write_text(content)
    with pytest.raises(planner_http.TokenError):
        planner_http.auth_headers()
    st = planner_token.state()
    assert st["winner"] == "stored" and st["error"]


# P5 -------------------------------------------------------------------------

def _with_client(body):
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr))
        client = TestClient(TestServer(app))
        await client.start_server()
        app["cookie_sessions"].add("dash-cookie")
        browser = {"Cookie": f"{app['cookie_name']}=dash-cookie"}
        try:
            await body(client, browser)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_api_get_answers_the_masked_state(home):
    planner_token.save(TOKEN)

    async def body(client, browser):
        resp = await client.get("/api/planner-token", headers=BEARER)
        assert resp.status == 200
        text = await resp.text()
        assert TOKEN not in text
        data = await resp.json()
        assert data["winner"] == "stored"
        assert data["sources"]["stored"]["masked"] == planner_token.mask(TOKEN)
        assert data["sources"]["env"]["set"] is False

    _with_client(body)


def test_api_put_and_delete_from_the_dashboard(home):
    async def body(client, browser):
        resp = await client.put("/api/planner-token", json={"token": TOKEN}, headers=browser)
        assert resp.status == 200
        text = await resp.text()
        assert TOKEN not in text
        assert (await resp.json())["winner"] == "stored"
        assert planner_token.read_stored() == TOKEN
        resp = await client.delete("/api/planner-token", headers=browser)
        assert resp.status == 200
        data = await resp.json()
        assert data["removed"] is True and data["winner"] == ""
        assert not planner_token.stored_path().exists()

    _with_client(body)


def test_api_put_refuses_a_bad_token(home):
    async def body(client, browser):
        for bad in ({"token": "a b"}, {"token": ""}, {"token": "x\ny"}, {"token": 5}, {}):
            resp = await client.put("/api/planner-token", json=bad, headers=browser)
            assert resp.status == 400, bad
        assert not planner_token.stored_path().exists()

    _with_client(body)


def test_api_changes_are_refused_to_a_bearer_caller(home):
    planner_token.save(TOKEN)

    async def body(client, browser):
        resp = await client.put("/api/planner-token", json={"token": OTHER}, headers=BEARER)
        assert resp.status == 403
        resp = await client.delete("/api/planner-token", headers=BEARER)
        assert resp.status == 403
        assert planner_token.read_stored() == TOKEN
        resp = await client.get("/api/planner-token")
        assert resp.status == 401

    _with_client(body)


# P6 -------------------------------------------------------------------------

def test_a_planner_get_sends_the_stored_token(home):
    planner_token.save(TOKEN)
    seen = {}

    class _Res:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"runs": []}'

    def opener(req: urllib.request.Request, timeout: float):
        seen["auth"] = req.get_header("Authorization")
        return _Res()

    planner_http.get("http://planner.example", "ws", "/api/delivery", opener=opener)
    assert seen["auth"] == f"Bearer {TOKEN}"
