"""The daemon's own descriptor census (claunch-ked8t)."""

from __future__ import annotations

import asyncio
import logging
import os
import sys

import pytest

from claude_launcher.daemon import fd_census


@pytest.fixture(autouse=True)
def _fresh():
    fd_census.reset()
    yield
    fd_census.reset()


def _fake_proc(monkeypatch, tmp_path, links):
    """A ``/proc/self/fd`` stand-in: ``links`` maps fd name -> readlink text."""
    fd_dir = tmp_path / "fd"
    fd_dir.mkdir(exist_ok=True)
    for name in os.listdir(fd_dir):
        os.remove(fd_dir / name)
    for name in links:
        (fd_dir / name).write_text("")
    real_readlink = os.readlink

    def readlink(path, *a, **kw):
        head, name = os.path.split(str(path))
        if os.path.normcase(head) == os.path.normcase(str(fd_dir)):
            if links.get(name) is None:
                raise FileNotFoundError(path)
            return links[name]
        return real_readlink(path, *a, **kw)

    monkeypatch.setattr(fd_census.os, "readlink", readlink)
    return str(fd_dir)


def _net(tmp_path, tcp="", unix=""):
    net = tmp_path / "net"
    net.mkdir(exist_ok=True)
    header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    (net / "tcp").write_text(header + tcp)
    (net / "unix").write_text("Num       RefCount Protocol Flags    Type St Inode Path\n" + unix)
    return str(net)


def test_without_proc_the_counts_are_unknown_not_zero(tmp_path):
    reading = fd_census.census(fd_dir=str(tmp_path / "absent"), net_dir=str(tmp_path))
    assert reading["supported"] is False
    assert reading["total"] is None and reading["by_kind"] is None and reading["top"] is None
    assert "does not exist" in reading["why"]


def test_descriptors_are_counted_by_kind_and_target(monkeypatch, tmp_path):
    home = "/home/u"
    links = {
        "0": "/dev/null",
        "3": "socket:[100]",
        "4": "socket:[100]",
        "5": "socket:[200]",
        "6": "socket:[999]",
        "7": "pipe:[55]",
        "8": "pipe:[56]",
        "9": "anon_inode:[eventfd]",
        "10": home + "/.claude-launcher/rag/sessions/index/12/data.vec",
        "11": home + "/.claude-launcher/rag/sessions/index/13/data.vec",
        "12": "/var/log/x.log (deleted)",
        "13": None,  # closed between the listing and the read
    }
    fd_dir = _fake_proc(monkeypatch, tmp_path, links)
    tcp = ("   0: 0100007F:20BA 0100007F:C350 08 00000000:00000000 00:00000000 "
           "00000000  1000        0 100 1 0000000000000000 20 4 30 10 -1\n")
    unix = "0000000000000000: 00000002 00000000 00010000 0001 01 200 /run/bd.sock\n"
    net = _net(tmp_path, tcp=tcp, unix=unix)

    reading = fd_census.census(fd_dir=fd_dir, net_dir=net, top=3, home=home)

    assert reading["supported"] is True
    assert reading["total"] == 11
    assert reading["unreadable"] == 1
    assert reading["max_fd"] == 13
    assert reading["by_kind"] == {
        "socket": 4, "pipe": 2, "file": 3, "dev": 1, "anon_inode:eventfd": 1,
    }
    tops = {t["target"]: t["count"] for t in reading["top"]}
    assert len(reading["top"]) == 3
    assert tops["tcp CLOSE_WAIT 127.0.0.1:50000"] == 2
    assert tops["~/.claude-launcher/rag/sessions/index/<n>"] == 2
    assert reading["delta"] is None


def test_the_answer_stays_bounded_at_many_descriptors(monkeypatch, tmp_path):
    links = {str(i): f"/data/{i}/f" for i in range(3, 2003)}
    fd_dir = _fake_proc(monkeypatch, tmp_path, links)
    reading = fd_census.census(fd_dir=fd_dir, net_dir=str(tmp_path / "nonet"), top=20)
    assert reading["total"] == 2000
    assert reading["groups"] == 1  # numbered directories fold into one row
    assert len(reading["top"]) <= 20


def test_the_second_reading_names_what_grew(monkeypatch, tmp_path):
    net = str(tmp_path / "nonet")
    fd_dir = _fake_proc(monkeypatch, tmp_path, {"3": "pipe:[1]", "4": "/srv/a/x"})
    fd_census.census(fd_dir=fd_dir, net_dir=net, now=1000.0)
    links = {"3": "pipe:[1]", "4": "/srv/a/x"}
    links.update({str(i): f"pipe:[{i}]" for i in range(10, 17)})
    fd_dir = _fake_proc(monkeypatch, tmp_path, links)

    reading = fd_census.census(fd_dir=fd_dir, net_dir=net, now=1025.0)

    delta = reading["delta"]
    assert delta["seconds"] == 25.0
    assert delta["total"] == 7
    assert delta["by_kind"] == {"pipe": 7}
    assert delta["top"][0] == {"target": "pipe", "change": 7}


def test_remember_false_leaves_the_base_in_place(monkeypatch, tmp_path):
    net = str(tmp_path / "nonet")
    fd_dir = _fake_proc(monkeypatch, tmp_path, {"3": "pipe:[1]"})
    fd_census.census(fd_dir=fd_dir, net_dir=net, now=1.0)
    fd_dir = _fake_proc(monkeypatch, tmp_path, {"3": "pipe:[1]", "4": "pipe:[2]"})
    fd_census.census(fd_dir=fd_dir, net_dir=net, now=2.0, remember=False)
    reading = fd_census.census(fd_dir=fd_dir, net_dir=net, now=3.0)
    assert reading["delta"]["since"] == 1.0 and reading["delta"]["total"] == 1


def test_tcp6_and_mapped_addresses_are_readable():
    assert fd_census._hex_addr("0100007F:1F90") == "127.0.0.1:8080"
    mapped = "0000000000000000FFFF00000100007F:0050"
    assert fd_census._hex_addr(mapped) == "127.0.0.1:80"


def test_the_clock_logs_only_past_the_floor_and_each_step():
    clock = fd_census.FdCensusClock(floor=1000, step=500)
    assert clock.should_log(None) is False
    assert clock.should_log(999) is False
    assert clock.should_log(1000) is True
    clock.logged_total = 1000
    assert clock.should_log(1499) is False
    assert clock.should_log(1500) is True


def test_a_pass_logs_one_line_when_due(monkeypatch, caplog):
    reading = {"supported": True, "total": 4000, "max_fd": 4100,
               "by_kind": {"socket": 3000, "pipe": 1000},
               "top": [{"target": "tcp CLOSE_WAIT 10.0.0.1:443", "count": 3000}],
               "delta": {"since": 0, "seconds": 60.0, "total": 17, "by_kind": {"socket": 17},
                         "top": [{"target": "tcp CLOSE_WAIT 10.0.0.1:443", "change": 17}]}}
    monkeypatch.setattr(fd_census, "census", lambda **kw: dict(reading))
    clock = fd_census.FdCensusClock(floor=1024, step=512)
    with caplog.at_level(logging.WARNING, logger="claunch.daemon.fd_census"):
        line = clock.pass_once()
        again = clock.pass_once()
    assert line and line.startswith("fd census: 4000 open")
    assert "+17 in 60s" in line and "tcp CLOSE_WAIT 10.0.0.1:443" in line
    assert again is None
    assert len([r for r in caplog.records if "fd census" in r.getMessage()]) == 1


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc/self/fd")
def test_the_real_proc_is_readable_and_sees_a_new_pipe():
    before = fd_census.census()
    r, w = os.pipe()
    try:
        after = fd_census.census()
    finally:
        os.close(r)
        os.close(w)
    assert after["supported"] is True
    assert after["delta"]["by_kind"].get("pipe") == 2


def test_the_api_requires_auth_and_clamps_top(home, monkeypatch):
    import time

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    asked = []

    def fake(**kw):
        asked.append(kw)
        n = kw["top"]
        return {"supported": True, "total": 500, "by_kind": {"pipe": 500},
                "top": [{"target": f"/d{i}", "count": 1} for i in range(n)], "delta": None}

    monkeypatch.setattr(fd_census, "census", fake)
    bearer = {"Authorization": "Bearer sekrit"}

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            for headers in ({}, {"Authorization": "Bearer wrong"}):
                resp = await client.get("/api/fd-census", headers=headers)
                assert resp.status == 401
            assert asked == []  # refused before reading anything
            resp = await client.get("/api/fd-census?top=100000", headers=bearer)
            assert len((await resp.json())["top"]) == 100
            resp = await client.get("/api/fd-census?top=0", headers=bearer)
            assert len((await resp.json())["top"]) == 1
            resp = await client.get("/api/fd-census", headers=bearer)
            assert len((await resp.json())["top"]) == fd_census.TOP
            resp = await client.get("/api/fd-census?remember=0", headers=bearer)
            assert asked[-1]["remember"] is False
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_api_answers_bounded_and_read_only(home):
    import time

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    bearer = {"Authorization": "Bearer sekrit"}

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.get("/api/fd-census?top=2", headers=bearer)
            assert resp.status == 200
            data = await resp.json()
            assert data["clock"]["log_floor"] == fd_census.LOG_FLOOR
            if sys.platform == "win32" or not os.path.isdir("/proc/self/fd"):
                assert data["supported"] is False and data["total"] is None
            else:
                assert data["supported"] is True and data["total"] > 0
                assert len(data["top"]) <= 2
            resp = await client.get("/api/fd-census?top=x", headers=bearer)
            assert resp.status == 400
            resp = await client.get("/api/fd-census")
            assert resp.status == 401
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())
