"""The unwindowed-load scanner (``daemon/window_unwindowed.py``).

The 2026-11-17 incident: a session's node:test + Playwright run went past
the window with no grant. These tests walk a fake ``/proc`` tree, so the
scan's rules are pinned without the machine's real processes.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

from claude_launcher.daemon import window_unwindowed as wu

BTIME = 1_700_000_000


def _sysconf(name, fallback):
    # The scanner's own fallbacks (``wu.scan``): Windows has no os.sysconf.
    try:
        return os.sysconf(name)
    except (AttributeError, ValueError, OSError):
        return fallback


PAGE = _sysconf("SC_PAGE_SIZE", 4096)
TICK = _sysconf("SC_CLK_TCK", 100.0)


def _proc(root: Path, pid: int, argv, env, *, ppid=1, start_ticks=100, rss_pages=256):
    d = root / str(pid)
    d.mkdir()
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    (d / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in env.items()) + b"\0")
    fields = ["S", str(ppid)] + ["0"] * 17 + [str(start_ticks), "0", str(rss_pages)] + ["0"] * 10
    (d / "stat").write_text(f"{pid} (x y) " + " ".join(fields))
    return d


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "proc"
    root.mkdir()
    (root / "stat").write_text(f"cpu 0 0\nbtime {BTIME}\n")
    return root


def _uid(root: Path) -> int:
    # The owner the scan compares against (``os.stat(pdir).st_uid``): the
    # fake tree is ours, so its owner is the reading uid. Windows has no
    # os.getuid and reports st_uid 0 for every file.
    return os.stat(root).st_uid


def _scan(root):
    return wu.scan(root, uid=_uid(root), platform="linux")


def test_finds_session_test_load_without_a_grant_and_groups_by_session(tmp_path):
    root = _root(tmp_path)
    sess = {"CLAUNCH_SESSION": "s6451-qf4-4", "PATH": "/bin"}
    _proc(root, 101, ["node", "--experimental-addon-modules", "--test", "a.test.ts"], sess,
          start_ticks=500)
    # node:test's per-file child: a plain node with NODE_TEST_CONTEXT.
    _proc(root, 102, ["/usr/bin/node", "b.test.ts"], dict(sess, NODE_TEST_CONTEXT="child-v8"),
          ppid=101, start_ticks=600)
    _proc(root, 103, ["/home/u/.cache/ms-playwright/chromium-1/chrome-linux/headless_shell",
                      "--headless", "--remote-debugging-pipe"], sess, start_ticks=700)
    _proc(root, 104, ["/home/u/.cache/ms-playwright/chromium-1/chrome-linux/headless_shell",
                      "--type=renderer"], sess, ppid=103, start_ticks=800)
    _proc(root, 201, ["python3", "-m", "pytest", "tests/x.py"], {"CLAUNCH_SESSION": "other"})
    snap = _scan(root)
    assert snap["supported"] is True
    groups = {g["session"]: g for g in snap["groups"]}
    assert set(groups) == {"s6451-qf4-4", "other"}
    g = groups["s6451-qf4-4"]
    assert g["processes"] == 4
    assert g["workers"] == 3  # the renderer is load, not a worker
    assert g["rss_bytes"] == 4 * 256 * PAGE
    assert g["kinds"] == {"node-test": 2, "chromium": 2}
    assert g["started_ts"] == round(BTIME + 500 / TICK, 1)
    assert "--test" in g["sample"]
    assert sorted(g["pids"]) == [101, 102, 103, 104]
    assert [101, 1, True, 256 * PAGE] in g["members"]


def test_skips_granted_sessionless_and_non_test_processes(tmp_path):
    root = _root(tmp_path)
    _proc(root, 10, ["node", "--test"], {"CLAUNCH_SESSION": "s", "CLAUNCH_WINDOW_GRANT_ID": "g1"})
    _proc(root, 11, ["python", "-m", "pytest"], {"PATH": "/bin"})  # no session: an operator
    _proc(root, 12, ["node", "/usr/lib/claude/cli.js"], {"CLAUNCH_SESSION": "s"})
    _proc(root, 13, ["bash", "-c", "sleep 1"], {"CLAUNCH_SESSION": "s"})
    _proc(root, 14, ["/usr/bin/chromium", "https://example.org"], {"CLAUNCH_SESSION": "s"})
    (root / "self").mkdir()  # non-numeric entries are not processes
    assert _scan(root)["groups"] == []


def test_classify_covers_the_runners():
    assert wu.classify(["pytest", "-q"]) == ("pytest", True)
    assert wu.classify(["/x/.venv/bin/python", "/x/.venv/bin/pytest"]) == ("pytest", True)
    assert wu.classify(["python", "-c", "import sys;exec(eval(sys.stdin.readline()))"]) == (
        "pytest", True)
    assert wu.classify(["node", "/r/node_modules/vitest/vitest.mjs", "run"]) == ("vitest", True)
    assert wu.classify(["node", "/r/node_modules/.bin/jest"]) == ("jest", True)
    assert wu.classify(["tsx", "--test", "a.ts"]) == ("node-test", True)
    assert wu.classify(["/r/target/debug/deps/mycrate-0123456789abcdef"]) == ("cargo-test", True)
    assert wu.classify(["python", "server.py"]) is None
    assert wu.classify(["node", "app.js"]) is None


def test_non_linux_reports_unsupported(tmp_path):
    snap = wu.scan(_root(tmp_path), platform="win32")
    assert snap == {"supported": False, "scanned_at": snap["scanned_at"],
                    "duration_ms": 0, "scanned": 0, "groups": []}


def test_other_uids_are_not_read(tmp_path):
    root = _root(tmp_path)
    _proc(root, 10, ["node", "--test"], {"CLAUNCH_SESSION": "s"})
    assert wu.scan(root, uid=_uid(root) + 1, platform="linux")["groups"] == []


class _Session:
    def __init__(self, held=False, exited=False):
        self.held_at = "t" if held else None
        self.exited = exited
        self.queued = []

    def queue_delivery(self, text):
        self.queued.append(text)
        return True

    async def deliver(self, text):  # the waking path: must not be used
        raise AssertionError("deliver() would wake a held session")


class _Manager:
    def __init__(self, sessions):
        self.sessions = sessions

    def get(self, name):
        if name not in self.sessions:
            raise KeyError(name)
        return self.sessions[name]


def _snap(*groups):
    return {"supported": True, "scanned_at": "t", "scanned_ts": time.time(),
            "groups": [dict(g) for g in groups]}


def _g(session, started=1.0):
    return {"session": session, "instance": "", "processes": 3, "workers": 2,
            "rss_bytes": 1 << 30, "sample": "node --test a.ts", "started_at": "t",
            "started_ts": started, "pids": [1], "members": [[1, 0, True, 0]]}


def test_clock_marks_orphans_and_notifies_a_live_session_once_per_run(tmp_path):
    # A held record is exited with held_at set (cflow_clock.is_held).
    live, held = _Session(), _Session(held=True, exited=True)
    manager = _Manager({"live": live, "held": held, "dead": _Session(exited=True)})
    scans = [_snap(_g("live"), _g("held"), _g("dead"), _g("gone")),
             _snap(_g("live"), _g("held")),
             _snap(_g("live", started=9.0))]

    clock = wu.UnwindowedClock(manager, interval=lambda: 30, scanner=lambda: scans.pop(0),
                               instance="", charge=lambda: True)

    async def run():
        await clock.tick()
        view = clock.view()
        flags = {g["session"]: (g["alive"], g["orphan"]) for g in view["groups"]}
        assert flags == {"live": (True, False), "held": (False, False),
                         "dead": (False, True), "gone": (False, True)}
        assert all("members" not in g for g in view["groups"])
        assert clock.snapshot()["groups"][0]["members"]  # the window still sees them
        assert len(live.queued) == 1 and "claunch window run --workers N" in live.queued[0]
        assert held.queued == []  # a held session is never told (nor woken)
        await clock.tick()
        assert len(live.queued) == 1  # same run: not told again
        await clock.tick()
        assert len(live.queued) == 2  # a new run (another start): told once more
        await clock.shutdown()

    asyncio.run(run())


def test_clock_off_keeps_no_snapshot_and_the_scan_runs_off_the_loop_thread():
    import threading

    seen = []

    def scanner():
        seen.append(threading.current_thread().name)
        return _snap()

    on = {"v": 30}
    clock = wu.UnwindowedClock(None, interval=lambda: on["v"], scanner=scanner,
                               instance="", charge=lambda: False)

    async def run():
        await clock.tick()
        assert seen and seen[0].startswith("window-unwindowed")
        assert seen[0] != threading.current_thread().name
        assert clock.snapshot()["charge"] is False
        on["v"] = 0
        await clock.tick()
        assert clock.snapshot() is None
        await clock.shutdown()

    asyncio.run(run())


def test_a_stale_snapshot_is_withheld():
    clock = wu.UnwindowedClock(None, interval=lambda: 30, scanner=_snap, instance="")
    clock._snapshot = dict(_snap(_g("s")), scanned_ts=time.time() - 3600)
    assert clock.snapshot() is None


def test_notice_names_the_wrapper():
    text = wu.notice_block(_g("s"))
    assert "outside the machine test window" in text
    assert "claunch window run --workers N -- <cmd>" in text


def test_a_window_waiter_or_holder_is_not_told_it_runs_outside_the_window():
    # 2026-11-17: a pytest queued for the window (the plugin acquires inside
    # the pytest process, so its environ never shows a grant) was told it ran
    # outside the window. Its pid is the waiter's; a child of it is covered too.
    waiting, outside = _Session(), _Session()
    manager = _Manager({"waiting": waiting, "outside": outside})
    covered_group = dict(_g("waiting"), members=[[10, 1, True, 0], [11, 10, True, 0]])
    mixed_group = dict(_g("outside"), members=[[20, 1, True, 0], [21, 99, True, 0]])
    clock = wu.UnwindowedClock(
        manager, interval=lambda: 30,
        scanner=lambda: _snap(covered_group, mixed_group),
        instance="", charge=lambda: True, covered=lambda: {10, 20})

    async def run():
        await clock.tick()
        assert waiting.queued == []
        assert len(outside.queued) == 1  # pid 21 is not under a covered pid
        await clock.shutdown()

    asyncio.run(run())


def test_uncovered_members_walks_parents():
    group = {"members": [[1, 0, True, 0], [2, 1, True, 0], [3, 2, False, 0], [4, 0, True, 0]]}
    assert [m[0] for m in wu.uncovered_members(group, {1})] == [4]
    assert wu.uncovered_members(group, set()) == group["members"]
    assert wu.uncovered_members({"members": []}, {1}) is None


def test_classify_reads_only_what_python_executes():
    # claunch-xavjh.1: the `claunch window run ... -- pytest` wrapper (a
    # python script whose own arguments name pytest) was listed as load.
    wrapper = ["/u/.local/share/uv/tools/claude-launcher/bin/python", "/u/.local/bin/claunch",
               "window", "run", "--wait", "1800", "--", "uv", "run", "--no-sync", "pytest", "-q"]
    assert wu.classify(wrapper) is None
    assert wu.classify(["python", "tool.py", "--runner", "/x/bin/pytest"]) is None
    assert wu.classify(["python", "-m", "claude_launcher", "window", "run", "--", "pytest"]) is None
    assert wu.classify(["python", "-c", "print('pytest')"]) is None
    # What pytest itself looks like still counts.
    assert wu.classify(["python", "-m", "pytest", "-q"]) == ("pytest", True)
    assert wu.classify(["python3", "-mpytest"]) == ("pytest", True)
    assert wu.classify(["python", "-u", "-X", "dev", "-W", "error", "-m", "pytest"]) == ("pytest", True)
    assert wu.classify(["python3", "-B", "/x/.venv/bin/pytest", "tests/a.py"]) == ("pytest", True)
    assert wu.classify(["python", "/x/Scripts/pytest-script.py"]) == ("pytest", True)


def test_the_view_leaves_out_what_the_window_holds_or_queues():
    # The notice and the charge already skipped covered pids (d3ea47a37); the
    # page's list did not, so queued and held runs showed as unwindowed load.
    held = dict(_g("held"), members=[[10, 1, True, 0], [11, 10, True, 0]])
    mixed = dict(_g("mixed"), processes=2, workers=2,
                 members=[[20, 1, True, 0], [21, 99, False, 0]])
    alone = _g("alone")
    clock = wu.UnwindowedClock(None, interval=lambda: 30,
                               scanner=lambda: _snap(held, mixed, alone), instance="")

    async def run():
        await clock.tick()
        view = clock.view(covered={10, 20})
        rows = {g["session"]: g for g in view["groups"]}
        assert set(rows) == {"mixed", "alone"} and view["windowed"] == 1
        assert rows["mixed"]["processes"] == 1 and rows["mixed"]["workers"] == 0
        assert rows["mixed"]["pids"] == [21]
        assert rows["alone"]["processes"] == 3  # untouched
        assert len(clock.view()["groups"]) == 3  # no covered set: no filter
        await clock.shutdown()

    asyncio.run(run())
