"""Section timings for the dashboard's two big reads (claunch-igq4t).

``GET /api/sessions`` and ``GET /api/beads`` each assemble thousands of rows,
and the flame graph and stall sampler could say what ran but not how one
request's wall clock divided between its stages. ``daemon/list_profile``
does that when ``CLAUNCH_LIST_PROFILE`` is set, and these tests pin the two
properties the call sites rely on: off, it costs nothing and logs nothing;
on, each request logs one line naming its stages.
"""

from __future__ import annotations

import asyncio
import logging

from claude_launcher.daemon import api as api_mod
from claude_launcher.daemon import list_profile
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

from test_api_wire import BEARER, _register_py_harness, _serve

API_LOG = "claunch.daemon.api"


def test_without_the_variable_every_call_is_a_no_op(monkeypatch):
    monkeypatch.delenv(list_profile.ENV, raising=False)
    prof = list_profile.profiler()
    assert not prof.enabled
    with prof.span("anything"):
        pass
    prof.add("x", 1.0)
    prof.count("rows")
    assert prof.line() == ""
    assert list_profile.log_line("sessions-list", prof) is None


def test_zero_also_means_off(monkeypatch):
    monkeypatch.setenv(list_profile.ENV, "0")
    assert not list_profile.profiler().enabled
    monkeypatch.setenv(list_profile.ENV, "1")
    assert list_profile.profiler().enabled


def test_a_profiler_names_each_section_largest_first(monkeypatch):
    monkeypatch.setenv(list_profile.ENV, "1")
    prof = list_profile.profiler()
    prof.add("small", 0.01)
    prof.add("big", 0.5)
    prof.add("big", 0.25)
    prof.count("rows", 3)
    line = prof.line()
    assert "big=0.750s" in line
    assert line.index("big=") < line.index("small=")
    assert "rows=3" in line
    assert line.startswith("total=")


def test_the_sessions_list_logs_one_profile_line_when_asked(
    home, tmp_path, monkeypatch, caplog
):
    """The route's stages reach the log, and nothing else changes: a request
    with the variable set answers the same rows it always did."""
    _register_py_harness()
    monkeypatch.setenv(list_profile.ENV, "1")
    caplog.set_level(logging.INFO, logger=API_LOG)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            for name in ("a1", "a2"):
                mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
            resp = await client.get("/api/sessions", headers=BEARER)
            assert resp.status == 200, await resp.text()
            body = await resp.json()
            assert sorted(r["name"] for r in body["sessions"]) == ["a1", "a2"]
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())

    lines = [r.getMessage() for r in caplog.records
             if "sessions-list profile" in r.getMessage()]
    assert lines, "no profile line was logged with CLAUNCH_LIST_PROFILE=1"
    line = lines[-1]
    # The stages this route pays for, named.
    for section in ("collect.rows", "encode", "plan", "rows="):
        assert section in line, (section, line)


def test_the_sessions_list_logs_nothing_when_off(home, tmp_path, monkeypatch, caplog):
    _register_py_harness()
    monkeypatch.delenv(list_profile.ENV, raising=False)
    caplog.set_level(logging.INFO, logger=API_LOG)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            resp = await client.get("/api/sessions", headers=BEARER)
            assert resp.status == 200, await resp.text()
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())

    assert not [r for r in caplog.records
                if "sessions-list profile" in r.getMessage()]
