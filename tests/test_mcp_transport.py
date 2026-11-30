"""``daemon.mcp_transport``: which entry Claude Code gets, and the switch back (claunch-2tt2r.2).

The default is ``http`` (plan decision d-migrate, the user's note: new
sessions switch first). Because of that default, both branches of
``install.mcp_server_def`` and the switch back to ``stdio`` are tested here
(the parent's accept note).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import config, install, store
from claude_launcher import request_context as rc
from claude_launcher import restart_wait_mcp
from claude_launcher.daemon import mcp_endpoint, mcp_transport


def _stdio():
    return install.mcp_server_def(install.STDIO)


# ------------------------------------------------------------ mcp_server_def

def test_the_stdio_branch_spawns_claunch_mcp():
    entry = install.mcp_server_def(install.STDIO)
    if sys.platform == "win32":
        assert entry == {"command": "cmd", "args": ["/c", "claunch", "mcp"]}
    else:
        assert entry == {"command": "claunch", "args": ["mcp"]}
    assert install.mcp_server_def() == entry  # other harnesses keep stdio


def test_the_http_branch_names_the_daemon_route_and_the_session_headers():
    entry = install.mcp_server_def(install.HTTP)
    assert entry["type"] == "http"
    assert entry["url"] == "${CLAUNCH_MCP_URL:-http://127.0.0.1:8378/mcp}"
    assert entry["headers"] == {
        "X-Claunch-Session": "${CLAUNCH_SESSION:-}",
        # The direct-HTTP fallback copies this entry's headers: without the
        # actor declaration a post was recorded as the person (claunch-lgpaw).
        "X-Claunch-Actor": "agent:${CLAUNCH_SESSION:-}",
        "Authorization": "Bearer ${CLAUNCH_MCP_TOKEN:-}",
    }
    assert "command" not in entry


def test_the_actor_template_is_dropped_by_the_judgement_when_the_session_is_unset():
    """``agent:`` from an unset session is not a declaration (claunch-lgpaw):
    it would fold to ``user`` through ``name_of``, so the judgement skips it
    and the next axis answers."""
    from claude_launcher.daemon import actors

    entry = install.mcp_server_def(install.HTTP)
    template = entry["headers"]["X-Claunch-Actor"]
    unset = template.replace("${CLAUNCH_SESSION:-}", "")

    class _Req:
        headers = {"X-Claunch-Actor": unset, "X-Claunch-Session": "s9"}

        def get(self, key, default=None):
            return default

    assert actors.parse_header(unset) == {"kind": "agent"}   # parses, nameless
    assert actors.for_request(_Req()) == {"kind": "agent", "name": "s9"}


def test_an_unknown_transport_is_refused():
    with pytest.raises(ValueError):
        install.mcp_server_def("sse")


def test_the_default_transport_is_http_and_a_setting_overrides_it():
    assert install.configured_transport() == install.HTTP
    store.set_daemon_field(install.TRANSPORT_KEY, "stdio")
    assert install.configured_transport() == install.STDIO
    assert install.claude_mcp_server_def() == _stdio()
    store.set_daemon_field(install.TRANSPORT_KEY, "bogus")
    assert install.configured_transport() == install.HTTP  # unreadable: the default


def test_a_project_install_writes_the_configured_entry(tmp_path):
    project = tmp_path / "proj"
    install.install_into_project(project)
    doc = json.loads((project / ".mcp.json").read_text())
    assert doc["mcpServers"]["claunch"]["type"] == "http"
    store.set_daemon_field(install.TRANSPORT_KEY, "stdio")
    install.install_into_project(project)
    doc = json.loads((project / ".mcp.json").read_text())
    assert doc["mcpServers"]["claunch"] == _stdio()


def test_a_global_install_writes_the_configured_entry():
    install.install_into_user()
    doc = json.loads(config.user_claude_json().read_text())
    assert doc["mcpServers"]["claunch"]["type"] == "http"


def test_harnesses_other_than_claude_keep_the_stdio_entry(tmp_path):
    install._json_mcp_lines(tmp_path)
    doc = json.loads((tmp_path / "mcp.json").read_text())
    assert doc["mcpServers"]["claunch"] == _stdio()


# ------------------------------------------------------------ spawn-time alignment

def _sdef(cwd=""):
    return SimpleNamespace(name="s-x", profile=None, cwd=cwd)


def _write(path: Path, servers: dict, **extra):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": servers, **extra}, indent=2) + "\n")


def _claunch(path: Path):
    return json.loads(path.read_text())["mcpServers"].get("claunch")


def test_align_moves_a_stdio_entry_to_http_and_back(tmp_path):
    user = config.user_claude_json()
    _write(user, {"claunch": _stdio(), "other": {"command": "x"}}, numStartups=7)
    project = tmp_path / "repo"
    _write(project / ".mcp.json", {"claunch": _stdio()})
    sub = project / "sub"
    sub.mkdir()

    written = mcp_transport.align(_sdef(str(sub)))
    assert sorted(written) == sorted([str(user), str(project / ".mcp.json")])
    assert _claunch(user) == install.mcp_server_def(install.HTTP)
    assert _claunch(project / ".mcp.json") == install.mcp_server_def(install.HTTP)
    doc = json.loads(user.read_text())
    assert doc["numStartups"] == 7 and doc["mcpServers"]["other"] == {"command": "x"}

    # the rollback: the setting back to stdio, the next spawn writes stdio
    store.set_daemon_field(install.TRANSPORT_KEY, "stdio")
    written = mcp_transport.align(_sdef(str(sub)))
    assert len(written) == 2
    assert _claunch(user) == _stdio()
    assert _claunch(project / ".mcp.json") == _stdio()


def test_align_does_not_write_a_file_that_already_matches():
    user = config.user_claude_json()
    _write(user, {"claunch": install.mcp_server_def(install.HTTP)})
    before = user.stat().st_mtime_ns
    os.utime(user, ns=(before - 10_000_000_000, before - 10_000_000_000))
    stamp = user.stat().st_mtime_ns
    assert mcp_transport.align(_sdef()) == []
    assert user.stat().st_mtime_ns == stamp


def test_align_leaves_an_entry_claunch_did_not_write(tmp_path):
    user = config.user_claude_json()
    custom = {"command": "/opt/my-claunch-wrapper", "args": ["--serve"]}
    _write(user, {"claunch": custom})
    _write(tmp_path / "p" / ".mcp.json", {"other": {"command": "x"}})
    assert mcp_transport.align(_sdef(str(tmp_path / "p"))) == []
    assert _claunch(user) == custom
    assert _claunch(tmp_path / "p" / ".mcp.json") is None


@pytest.mark.parametrize("entry,ours", [
    ({"command": "claunch", "args": ["mcp"]}, True),
    ({"command": "/usr/local/bin/claunch", "args": ["mcp"]}, True),
    ({"command": "cmd", "args": ["/c", "claunch", "mcp"]}, True),
    ({"command": "cmd", "args": ["/c", "other", "mcp"]}, False),
    ({"type": "http", "url": "x", "headers": {"X-Claunch-Session": "s"}}, True),
    ({"type": "http", "url": "x"}, False),
    ({"command": "claunch", "args": ["mesh", "mcp-x"]}, False),
    ("not a dict", False),
])
def test_is_ours(entry, ours):
    assert mcp_transport.is_ours(entry) is ours


# ------------------------------------------------------------ the session env

def test_the_session_env_names_this_daemons_mcp_url():
    assert mcp_endpoint.http_url({"host": "0.0.0.0", "port": 9001}) == "http://127.0.0.1:9001/mcp"
    assert mcp_endpoint.http_url({"host": "10.0.0.2", "port": 9001}) == "http://10.0.0.2:9001/mcp"
    assert mcp_endpoint.http_url() == "http://127.0.0.1:8378/mcp"  # no daemon.json: the config


# ------------------------------------------------------------ the setting: web API and CLI

def _api(fn):
    from claude_launcher.daemon import api

    async def main():
        app = web.Application()
        app.router.add_get("/api/mcp-transport", api.h_mcp_transport_get)
        app.router.add_put("/api/mcp-transport", api.h_mcp_transport_set)
        async with TestClient(TestServer(app)) as client:
            return await fn(client)
    return asyncio.run(main())


def test_the_settings_api_reads_and_switches_the_transport():
    async def go(client):
        resp = await client.get("/api/mcp-transport")
        data = await resp.json()
        assert data["transport"] == "http" and data["default"] == "http"
        assert data["choices"] == ["stdio", "http"]
        resp = await client.put("/api/mcp-transport", json={"transport": "stdio"})
        assert resp.status == 200 and (await resp.json())["transport"] == "stdio"
        resp = await client.put("/api/mcp-transport", json={"transport": "sse"})
        assert resp.status == 400
    _api(go)
    assert install.configured_transport() == install.STDIO


def test_the_cli_refuses_an_unknown_transport(capsys, monkeypatch):
    from claude_launcher import cli_sessions

    monkeypatch.setattr(cli_sessions.daemon_client, "connect", lambda: None)
    args = SimpleNamespace(key="mcp_transport", value="sse")
    assert cli_sessions._cmd_daemon_config(args) == 1
    assert "mcp_transport must be one of" in capsys.readouterr().err
    args = SimpleNamespace(key="mcp_transport", value="STDIO")
    assert cli_sessions._cmd_daemon_config(args) == 0
    assert install.configured_transport() == install.STDIO


def test_the_settings_card_is_on_the_settings_page():
    static = Path(install.__file__).parent / "web" / "static"
    app = (static / "app.js").read_text(encoding="utf-8")
    assert "view.appendChild(mcpTransportCard());" in app
    assert '"/api/mcp-transport"' in app
    i18n = (static / "i18n.js").read_text(encoding="utf-8")
    for key in ("what", "saved", "open"):
        assert f'"settings.mcpTransportCard.{key}"' in i18n


# ------------------------------------------------------------ a wait the daemon cannot outlive

def test_await_daemon_restart_says_at_once_that_an_http_call_ends_with_the_daemon(monkeypatch):
    monkeypatch.setattr(restart_wait_mcp, "_register",
                        lambda *a: pytest.fail("an HTTP call must not register a wait"))
    rc.set_mode(rc.DAEMON)
    try:
        # A call the daemon serves: the endpoint enters call_scope around it
        # (daemon/mcp_endpoint.execute). Outside that scope the mode alone
        # does not make the call one the restart would end (claunch-trh9f.16.2).
        ctx = rc.RequestContext(session="s-a", cwd="/w", env={"CLAUNCH_SESSION": "s-a"})
        with rc.call_scope(), rc.bind(ctx):
            answer = restart_wait_mcp.call_tool(restart_wait_mcp.TOOL, {})
    finally:
        rc.set_mode(rc.PROCESS)
    assert answer["supported"] is False and answer["restarted"] is False
    assert "HTTP" in answer["reason"]


# ------------------------------------------- an adopted session's env (review)
def _proc(tmp_path, pid, env):
    d = tmp_path / "proc" / str(pid)
    d.mkdir(parents=True)
    (d / "environ").write_bytes(b"".join(f"{k}={v}".encode() + b"\0" for k, v in env.items()))
    return tmp_path / "proc"


def test_an_adopted_process_env_is_read_back_when_it_is_that_session(tmp_path):
    root = _proc(tmp_path, 4242, {"CLAUNCH_SESSION": "a1", "MARK": "x=y"})
    assert mcp_transport.adopted_env(4242, "a1", proc_root=root) == {
        "CLAUNCH_SESSION": "a1", "MARK": "x=y"}


def test_a_process_of_another_session_or_no_process_gives_no_env(tmp_path):
    root = _proc(tmp_path, 4242, {"CLAUNCH_SESSION": "other"})
    assert mcp_transport.adopted_env(4242, "a1", proc_root=root) is None
    assert mcp_transport.adopted_env(4243, "a1", proc_root=root) is None
    assert mcp_transport.adopted_env(None, "a1", proc_root=root) is None
    assert mcp_transport.adopted_env("x", "a1", proc_root=root) is None
    assert mcp_transport.adopted_env(0, "a1", proc_root=root) is None


def test_the_session_source_answers_from_launch_env_or_none():
    class _S:
        def __init__(self, env):
            self.launch_env = env
            self.launch_cwd = None
            self.sdef = type("D", (), {"cwd": "/w"})()

    class _M:
        sessions = {"a": _S({"CLAUNCH_SESSION": "a"}), "b": _S(None)}

        def get(self, name):
            return self.sessions[name]

    source = mcp_transport.session_source(_M())
    assert source("a") == ({"CLAUNCH_SESSION": "a"}, "/w")
    assert source("b") is None
    assert source("missing") is None
