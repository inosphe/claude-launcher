"""Host text history is bounded, authenticated and never sends terminal input."""
import asyncio
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import clipboard
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager


def test_history_deduplicates_bounds_and_recovers():
    async def run():
        current = ["한글\ntext"]
        history = clipboard.History(lambda: current[0])
        await history.sample()
        await history.sample()
        assert len(history.items) == 1
        assert history.items[0]["text"] == current[0]
        for i in range(40):
            current[0] = str(i)
            await history.sample()
        assert len(history.items) == 30
        current[0] = "20"
        await history.sample()
        assert history.items[0]["text"] == "20"
        assert len(history.items) == 30
        current[0] = "x" * (clipboard.MAX_TEXT + 1)
        await history.sample()
        assert history.error
        assert history.items[0]["text"] == "20"
        current[0] = ""
        await history.sample()
        assert history.error is None
        assert len(history.items) == 30
        def busy():
            raise OSError("busy")
        history.reader = busy
        await history.sample()
        assert history.error == "busy"
        assert len(history.items) == 30
    asyncio.run(run())


def test_authenticated_history_delete_and_clear(home):
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "secret", started_at=time.monotonic())
        history = app["clipboard"]
        history.reader = lambda: "<script>한글</script>\nsecond line"
        async with TestClient(TestServer(app)) as client:
            assert (await client.get("/api/clipboard")).status == 401
            assert (await client.delete("/api/clipboard")).status == 401
            headers = {"Authorization": "Bearer secret"}
            response = await client.get("/api/clipboard", headers=headers)
            assert response.headers["Cache-Control"] == "no-store"
            doc = await response.json()
            assert doc["items"][0]["text"] == history.reader()
            item_id = doc["items"][0]["id"]
            assert (await client.delete(f"/api/clipboard/{item_id}", headers=headers)).status == 200
            # Deletion must not re-add the unchanged system clipboard.
            assert (await (await client.get("/api/clipboard", headers=headers)).json())["items"] == []
            history.reader = lambda: "next"
            await history.sample()
            assert (await client.delete("/api/clipboard", headers=headers)).status == 200
            assert (await (await client.get("/api/clipboard", headers=headers)).json())["items"] == []
        await mgr.shutdown_all()
    asyncio.run(run())


def test_a_browser_copy_joins_the_history_without_touching_the_host(home):
    # The web terminal posts what an OSC 52 write put on the browser's
    # clipboard (claunch-fqw4k): it lands first in the history the menu reads,
    # and the host clipboard it never came from is not re-recorded over it.
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "secret", started_at=time.monotonic())
        history = app["clipboard"]
        history.reader = lambda: "on the host"
        async with TestClient(TestServer(app)) as client:
            assert (await client.post("/api/clipboard", json={"text": "x"})).status == 401
            headers = {"Authorization": "Bearer secret"}
            await history.sample()
            response = await client.post("/api/clipboard", json={"text": "한글 <copy>\nline two"},
                                         headers=headers)
            assert response.status == 200
            assert response.headers["Cache-Control"] == "no-store"
            assert (await response.json())["item"]["text"] == "한글 <copy>\nline two"
            items = (await (await client.get("/api/clipboard", headers=headers)).json())["items"]
            assert [item["text"] for item in items] == ["한글 <copy>\nline two", "on the host"]
            # The page relays host entries only (claunch-tn5ba): one it posted
            # is on the browser's clipboard already.
            assert [item["source"] for item in items] == ["browser", "host"]
            # The same text again moves to the front instead of repeating.
            await client.post("/api/clipboard", json={"text": "on the host"}, headers=headers)
            items = (await (await client.get("/api/clipboard", headers=headers)).json())["items"]
            assert [item["text"] for item in items] == ["on the host", "한글 <copy>\nline two"]
            for body in ({"text": ""}, {"text": 3}, {}, ["text"]):
                assert (await client.post("/api/clipboard", json=body, headers=headers)).status == 400
            assert (await client.post("/api/clipboard", data="not json", headers=headers)).status == 400
            too_long = {"text": "x" * (clipboard.MAX_TEXT + 1)}
            assert (await client.post("/api/clipboard", json=too_long, headers=headers)).status == 413
            assert len((await (await client.get("/api/clipboard", headers=headers)).json())["items"]) == 2
        await mgr.shutdown_all()
    asyncio.run(run())


class _SetDatetime(datetime):
    """``datetime`` whose ``now()`` is a clock the test sets: one second later
    on every reading (claunch-gkdp7). The host's ``time.time()`` steps back
    0.55-0.61 s about every 32 s, so a host reading on either side of a stamp
    did not bound it."""

    readings: list = []

    @classmethod
    def now(cls, tz=None):
        value = datetime(2026, 11, 27, 5, 0, tzinfo=timezone.utc) + timedelta(
            seconds=len(cls.readings))
        cls.readings.append(value)
        return value if tz is not None else value.replace(tzinfo=None)


def test_the_history_carries_the_daemon_clock(home, monkeypatch):
    # A host-copy watch (claunch-tn5ba) ages ``copied_at`` against ``now``,
    # the daemon's clock in the same response, so the browser's clock and its
    # skew play no part.
    monkeypatch.setattr(_SetDatetime, "readings", [])
    monkeypatch.setattr(clipboard, "datetime", _SetDatetime)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "secret", started_at=time.monotonic())
        app["clipboard"].reader = lambda: "copied"
        before = _SetDatetime.now(timezone.utc)  # the app's own sampler starts with the server
        async with TestClient(TestServer(app)) as client:
            headers = {"Authorization": "Bearer secret"}
            doc = await (await client.get("/api/clipboard", headers=headers)).json()
            now = datetime.fromisoformat(doc["now"])
            copied_at = datetime.fromisoformat(doc["items"][0]["copied_at"])
            assert before < copied_at < now <= _SetDatetime.readings[-1]
            # both stamps are readings of the clock the module was given
            assert {copied_at, now} <= set(_SetDatetime.readings)
            assert doc["epoch"] == app["clipboard"].epoch
        await mgr.shutdown_all()
    asyncio.run(run())


def test_a_new_history_counts_ids_in_a_new_epoch():
    # A restarted daemon's History numbers its entries from one again; the
    # epoch is what tells a watch that its held id is from the old run
    # (claunch-tn5ba).
    async def run():
        first = clipboard.History(lambda: "copied")
        second = clipboard.History(lambda: "copied")
        await first.sample()
        await second.sample()
        assert first.items[0]["id"] == second.items[0]["id"] == "1"
        assert first.epoch != second.epoch
    asyncio.run(run())


def test_windows_reads_are_one_at_a_time_across_apps(monkeypatch):
    # Two apps in one process each sample on their own thread. OpenClipboard
    # with no window belongs to the process, so a second open succeeds while
    # the first still reads, and its close frees that data: 0xc0000374
    # (claunch-lxwwf). A fake user32/kernel32 counts the readers inside.
    pytest.importorskip("ctypes.wintypes")
    import threading

    state = {"inside": 0, "most": 0}
    guard = threading.Lock()
    text = "x".encode("utf-16-le") + b"\0\0"
    buf = __import__("ctypes").create_string_buffer(text, len(text))

    class Fn:
        def __init__(self, call):
            self.call = call
            self.argtypes = self.restype = None

        def __call__(self, *args):
            return self.call(*args)

    def open_clipboard(_hwnd):
        with guard:
            state["inside"] += 1
            state["most"] = max(state["most"], state["inside"])
        time.sleep(0.01)
        return True

    def close_clipboard():
        with guard:
            state["inside"] -= 1
        return True

    calls = {
        "OpenClipboard": open_clipboard,
        "CloseClipboard": close_clipboard,
        "GetClipboardData": lambda _fmt: 1,
        "GlobalSize": lambda _h: len(text),
        "GlobalLock": lambda _h: __import__("ctypes").addressof(buf),
        "GlobalUnlock": lambda _h: True,
    }

    class Dll:
        def __init__(self, *_args, **_kw):
            for name, call in calls.items():
                setattr(self, name, Fn(call))

    monkeypatch.setattr(clipboard.ctypes, "WinDLL", Dll, raising=False)
    got = []
    threads = [threading.Thread(target=lambda: got.append(clipboard._read_windows()))
               for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert got == ["x"] * 8
    assert state["most"] == 1


@pytest.mark.skipif(sys.platform == "win32",
                    reason="Windows reads in-process, outside this guard (claunch-lxwwf)")
def test_a_served_app_reads_no_clipboard_under_the_suite(home, monkeypatch):
    # The history an app samples every second while it is served reaches the
    # Linux route through read_text; conftest has made that route read nothing.
    monkeypatch.setattr(clipboard, "read_command", lambda argv: pytest.fail("ran a tool"))
    monkeypatch.setattr(clipboard, "_wsl_bridge",
                        lambda: pytest.fail("started powershell.exe"))

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "secret", started_at=time.monotonic())
        history = app["clipboard"]
        await history.sample()
        # Off Linux there is no route to read: sample() reports that, and it
        # reads nothing either way.
        unsupported = None if sys.platform.startswith("linux") else (
            f"Host clipboard is not supported on {sys.platform}")
        assert history.items == [] and history.error == unsupported
        await mgr.shutdown_all()
    asyncio.run(run())
