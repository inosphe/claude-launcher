"""Retained session archive: lifecycle, persistence and HTTP surface."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import db, paths
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import ManagerError, SessionManager
from claude_launcher.daemon.mesh import Member, MeshManager
from claude_launcher.daemon.session import DeadSession, Session


def _aside(body: dict, *keys: str) -> dict:
    """The route's own fields, without the mutation envelope beside them.

    Every session mutation also answers ``changed``/``removed`` (claunch-zfxol):
    the rows it left behind and the collection version. An assertion about the
    names this route reports reads those keys only.
    """
    return {key: body[key] for key in keys}


def manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


def add_dead(mgr: SessionManager, name: str, *, archived_at=None) -> DeadSession:
    record = DeadSession(
        SessionDef(name=name, harness="claude", cwd="C:/work"),
        exit_code=0,
        archived_at=archived_at,
    )
    mgr._sessions[name] = record
    return record


class FakeLive(DeadSession):
    """A record that reads as running until its shutdown lands.

    Built on DeadSession so the registry can persist it like any other
    record; what it adds is the one thing under test — a shutdown that ends
    asynchronously, which is why an archive cannot simply follow a kill.
    """

    def __init__(self, sdef) -> None:
        super().__init__(sdef, exit_code=None)
        self.exited = False
        self.graces: list = []

    def status(self, threshold=None) -> str:
        return "exited" if self.exited else "idle"

    def kill(self, *, force: bool = False) -> None:
        # What the real Session.kill does: signal, and leave `exited` to the
        # reader task. An archive pressed straight after one finds it running.
        self.graces.append(("kill", force))

    async def shutdown(self, grace: float = 5.0) -> None:
        self.graces.append(("shutdown", grace))
        self.exited = True
        self.exit_code = 0


def add_live(mgr: SessionManager, name: str) -> FakeLive:
    record = FakeLive(SessionDef(name=name, harness="claude", cwd="C:/work"))
    mgr._sessions[name] = record
    return record


def test_archive_retains_the_record_across_restart_and_respawn_clears_it(
    home, monkeypatch
):
    mgr = manager()
    add_dead(mgr, "old")

    archived = mgr.archive("old")
    assert archived.archived_at
    assert archived.info()["archived_at"] == archived.archived_at
    first = archived.archived_at
    assert mgr.archive("old").archived_at == first  # idempotent

    saved = db.open_default().load_all()
    assert saved[0]["archived_at"] == first
    assert saved[0]["def"]["name"] == "old"

    restarted = manager()
    assert restarted.restore_all() == []
    record = restarted.get("old")
    assert record.exited and record.archived_at == first

    def fake_create(sdef, **kwargs):
        live = SimpleNamespace(sdef=sdef, exited=False, archived_at=None)
        restarted._sessions[sdef.name] = live
        return live

    monkeypatch.setattr(restarted, "create", fake_create)
    live = restarted.respawn("old")
    assert live.archived_at is None


def test_archive_takes_the_session_directory_and_keeps_the_record(home):
    # Filing is also the clean (claunch-i0vje.2): the same removal
    # `clear-sessions --logs` makes, reached from every way of filing.
    mgr = manager()
    add_dead(mgr, "old")
    taken = paths.session_dir("old")
    (taken / "scratch" / "proof").mkdir(parents=True)
    (taken / "scratch" / "proof" / "note.txt").write_text("x", encoding="utf-8")
    (taken / "output.log").write_text("captured\n", encoding="utf-8")
    (taken / "uploads").mkdir()
    (taken / "uploads" / "a.txt").write_text("y", encoding="utf-8")

    archived = mgr.archive("old")

    assert archived.archived_at
    assert not taken.exists()
    assert [s.sdef.name for s in mgr.list()] == ["old"]
    assert db.open_default().load_all()[0]["archived_at"] == archived.archived_at


def test_a_second_archive_takes_what_an_earlier_filing_left(home):
    # A record filed before this rule existed -- or one whose removal hit a
    # file still open on Windows -- keeps its directory until it is archived
    # again. The archive time does not move when it does.
    mgr = manager()
    add_dead(mgr, "legacy", archived_at="2026-08-27T00:00:00+00:00")
    taken = paths.session_dir("legacy")
    taken.mkdir(parents=True)
    (taken / "output.log").write_text("old\n", encoding="utf-8")

    assert mgr.archive("legacy").archived_at == "2026-08-27T00:00:00+00:00"
    assert not taken.exists()


def test_a_resumed_record_gets_an_empty_directory_back(home):
    # The clean does not make the record unresumable: the session constructor
    # makes the directory and the scratch again and starts a fresh log. What
    # the clean took is the output that used to be there.
    mgr = manager()
    add_dead(mgr, "revived")
    taken = paths.session_dir("revived")
    taken.mkdir(parents=True)
    (taken / "output.log").write_text("old\n", encoding="utf-8")
    mgr.archive("revived")
    assert not taken.exists()

    async def run():
        live = Session(
            SessionDef(name="revived", harness="claude", cwd="C:/work"),
            idle_threshold=0.5, scrollback=200,
        )
        try:
            assert taken.is_dir()
            assert paths.session_scratch_dir("revived").is_dir()
            assert (taken / "output.log").read_text(encoding="utf-8") == ""
        finally:
            live._log.close()

    asyncio.run(run())


def test_archived_records_are_not_swept_at_boot(home):
    # A restart retires every exited record it does not relaunch and owes each
    # one a board sweep — the release of any issue still claiming a dead
    # session as its worker. An archived record is exempt: it was filed away
    # by the operator and swept when it first exited, so re-sweeping it on
    # every boot is churn (and, at archive scale, a slow boot for nothing).
    mgr = manager()
    add_dead(mgr, "killed")                                   # plain exited
    add_dead(mgr, "filed", archived_at="2026-08-27T00:00:00+00:00")
    mgr.persist()

    restarted = manager()
    assert restarted.restore_all() == []
    swept = {d.sdef.name for d in restarted.take_retired_for_sweep()}
    assert swept == {"killed"}


def test_a_swept_ending_is_not_swept_again_at_boot(home):
    # claunch-fh8u1.2. Every boot used to sweep every exited record again,
    # and the one sweep write that changes no state -- the ORPHANED
    # FOLLOW-UP comment -- piled up once per restart (29 copies on one
    # issue). The sweep stamps ``swept_at``, persist carries it, and the
    # stamped record is not owed a sweep any more.
    mgr = manager()
    add_dead(mgr, "fresh")
    add_dead(mgr, "swept").swept_at = "2026-09-24T07:51:00+00:00"
    mgr.persist()

    restarted = manager()
    assert restarted.restore_all() == []
    assert restarted.get("swept").swept_at == "2026-09-24T07:51:00+00:00"
    swept = {d.sdef.name for d in restarted.take_retired_for_sweep()}
    assert swept == {"fresh"}


def test_archive_alone_refuses_a_running_session_and_names_the_verb(home):
    # The filing half on its own still refuses: a record written as archived
    # while its program runs would say something that is not true yet. The
    # refusal names stop_and_archive, which is what every operator route
    # calls — the refusal is only reachable from the bulk "archive the exited
    # ones" pass, where selecting nothing live is the point.
    mgr = manager()
    mgr._sessions["live"] = SimpleNamespace(
        sdef=SessionDef(name="live", harness="claude", cwd="C:/work"),
        exited=False,
    )
    with pytest.raises(ManagerError, match="stop_and_archive"):
        mgr.archive("live")


@pytest.mark.parametrize("force, grace", [(False, 5.0), (True, 0.0)])
def test_stop_and_archive_ends_a_running_session_in_the_same_call(
    home, force, grace
):
    # The point of the verb: archive is available while a session runs, and
    # the record it leaves is both ended and filed. The stop is shutdown()
    # rather than kill() because kill only signals — the exit lands later,
    # and an archive written in between would be refused.
    mgr = manager()
    live = add_live(mgr, "busy")

    archived = asyncio.run(mgr.stop_and_archive("busy", force=force))

    assert live.exited
    assert live.graces == [("shutdown", grace)]
    assert archived.archived_at
    assert archived is live

    mgr.flush_persist()  # the registry write runs off the loop (claunch-4p0st.4)
    saved = {row["def"]["name"]: row for row in db.open_default().load_all()}
    assert saved["busy"]["archived_at"] == live.archived_at
    assert saved["busy"]["was_running"] is False

    kinds = [row["kind"] for row in mgr.events.rows(live)]
    assert kinds == ["kill", "archive"]


def test_stop_and_archive_on_an_exited_record_is_plain_archive(home):
    # Nothing to end, so nothing is ended: the verb is the always-available
    # entry point, not a second way to kill something.
    mgr = manager()
    dead = add_dead(mgr, "old")

    archived = asyncio.run(mgr.stop_and_archive("old"))
    assert archived.archived_at
    assert [row["kind"] for row in mgr.events.rows(dead)] == ["archive"]

    first = archived.archived_at
    assert asyncio.run(mgr.stop_and_archive("old")).archived_at == first


@pytest.mark.parametrize("connected", [False, True])
@pytest.mark.parametrize("restart", [False, True])
def test_join_briefing_excludes_archived_sessions(home, connected, restart):
    mgr = manager()
    add_dead(mgr, "old")
    mgr.archive("old")
    if restart:
        mgr = manager()
        mgr.restore_all()
    assert mgr.get("old").archived_at

    mm = MeshManager(mgr)
    mm.create("team")
    mesh = mm.get("team")
    me = Member("me", "self", role="worker", wired=True)
    mesh.members = {"me": me, "archived-peer": Member("archived-peer", "old")}
    mesh.set_member_pair("me", "archived-peer", connected)

    block = mm.briefing_block(mesh, me)
    assert "members: (nobody else yet)\n" in block
    assert "archived-peer" not in block
    assert "other member(s)" not in block
    assert "archived-peer" in mesh.members


def test_archive_api_handles_one_or_every_unarchived_exited_record(home):
    async def run():
        mgr = manager()
        add_dead(mgr, "one")
        add_dead(mgr, "two")
        add_dead(mgr, "already", archived_at="2026-08-27T00:00:00+00:00")
        app = build_app(mgr, "sekrit", started_at=0.0)
        client = TestClient(TestServer(app))
        await client.start_server()
        headers = {"Authorization": "Bearer sekrit"}
        try:
            response = await client.post("/api/sessions/one/archive", headers=headers)
            assert response.status == 200
            assert (await response.json())["archived_at"]

            response = await client.post("/api/sessions/archive", headers=headers)
            assert response.status == 200
            body = await response.json()
            assert _aside(body, "archived", "failed") == {"archived": ["two"], "failed": []}

            # The archived records are the point of this test, so the read
            # names `state=all` -- the list's default is `current` now and
            # leaves them out (claunch-0ephi.9).
            response = await client.get("/api/sessions?state=all", headers=headers)
            rows = {row["name"]: row for row in (await response.json())["sessions"]}
            assert all(rows[name]["archived_at"] for name in ("one", "two", "already"))
        finally:
            await client.close()

    asyncio.run(run())


def test_archive_route_stops_a_running_session_and_files_it_in_one_call(home):
    # The operator-facing half of the same decision: the route answers for a
    # live session too, and the reply distinguishes the call that ended one
    # from the call that filed a record already dead. The bulk route keeps
    # its own meaning — it is labelled "archive the exited ones" and skips
    # the live session rather than ending it.
    async def run():
        mgr = manager()
        live = add_live(mgr, "busy")
        add_dead(mgr, "old")
        app = build_app(mgr, "sekrit", started_at=0.0)
        client = TestClient(TestServer(app))
        await client.start_server()
        headers = {"Authorization": "Bearer sekrit"}
        try:
            # A wind-down standing for this session is dropped, not awaited:
            # archiving leaves the session no turn to settle anything in.
            app["beads"].winddowns["busy"] = object()

            response = await client.post("/api/sessions/busy/archive", headers=headers)
            assert response.status == 200
            body = await response.json()
            assert body["stopped"] is True
            assert body["archived_at"]
            assert live.exited and live.graces == [("shutdown", 5.0)]
            assert "busy" not in app["beads"].winddowns

            # An already-exited record is filed without claiming to have
            # stopped anything.
            response = await client.post("/api/sessions/old/archive", headers=headers)
            body = await response.json()
            assert body["archived_at"] and "stopped" not in body
        finally:
            await client.close()

    asyncio.run(run())


def test_bulk_archive_leaves_a_running_session_alone(home):
    async def run():
        mgr = manager()
        live = add_live(mgr, "busy")
        add_dead(mgr, "old")
        app = build_app(mgr, "sekrit", started_at=0.0)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            response = await client.post(
                "/api/sessions/archive", headers={"Authorization": "Bearer sekrit"}
            )
            assert _aside(await response.json(), "archived", "failed") == {
                "archived": ["old"], "failed": []}
            assert not live.exited and live.archived_at is None
        finally:
            await client.close()

    asyncio.run(run())


def test_archive_on_the_loop_deletes_the_directory_on_a_worker_thread(
    home, monkeypatch,
):
    # The auto archive clock files a batch per tick, and each deletion walks
    # every file the directory holds: on the loop that stalled the daemon for
    # 6.768s (claunch-4p0st.1.1.1). On a running loop archive moves the tree
    # aside and deletes it on a worker thread.
    import threading

    from claude_launcher.daemon import manager as manager_mod

    seen: list = []
    real = manager_mod._remove_tree

    def spy(path):
        seen.append((threading.get_ident(), path))
        real(path)

    monkeypatch.setattr(manager_mod, "_remove_tree", spy)
    mgr = manager()
    record = add_dead(mgr, "big")
    taken = paths.session_dir("big")
    (taken / "scratch").mkdir(parents=True)
    (taken / "scratch" / "a.txt").write_text("x", encoding="utf-8")

    async def run():
        loop_thread = threading.get_ident()
        archived = mgr.archive("big")
        # Gone from its place as soon as archive returns: the rename is on
        # the loop, so the record never names a directory still there.
        assert archived.archived_at
        assert not taken.exists()
        for _ in range(200):
            if seen and not seen[0][1].exists():
                break
            await asyncio.sleep(0.01)
        assert seen, "the moved tree was never deleted"
        thread, moved = seen[0]
        assert thread != loop_thread, "the tree was deleted on the event loop's thread"
        assert moved.parent == paths.sessions_trash_root()
        assert not moved.exists()

    asyncio.run(run())
    event = [e for e in mgr.events.rows(record) if e["kind"] == "archive"]
    assert event and event[-1]["details"]["cleaned"] is True


def test_a_respawn_while_the_old_tree_is_deleted_keeps_its_new_directory(
    home, monkeypatch,
):
    # The worker deletes the moved tree, never sessions/<name>: a session
    # that comes back while that deletion runs keeps the directory its
    # constructor made.
    from claude_launcher.daemon import manager as manager_mod

    gate: list = []
    real = manager_mod._remove_tree

    def held(path):
        gate.append(path)
        real(path)

    monkeypatch.setattr(manager_mod, "_remove_tree", held)
    mgr = manager()
    add_dead(mgr, "back")
    taken = paths.session_dir("back")
    taken.mkdir(parents=True)
    (taken / "output.log").write_text("old\n", encoding="utf-8")

    async def run():
        mgr.archive("back")
        live = Session(
            SessionDef(name="back", harness="claude", cwd="C:/work"),
            idle_threshold=0.5, scrollback=200,
        )
        try:
            for _ in range(200):
                if gate and not gate[0].exists():
                    break
                await asyncio.sleep(0.01)
            assert gate and gate[0] != taken
            assert taken.is_dir()
            assert (taken / "output.log").read_text(encoding="utf-8") == ""
        finally:
            live._log.close()

    asyncio.run(run())


def test_a_directory_that_cannot_be_moved_stays_and_reads_not_cleaned(
    home, monkeypatch,
):
    # A rename refused (a file still open on Windows) leaves the directory in
    # place for a later archive, as an unfinished removal did before.
    from claude_launcher.daemon import manager as manager_mod

    def refuse(src, dst):
        raise PermissionError("in use")

    monkeypatch.setattr(manager_mod.os, "replace", refuse)
    mgr = manager()
    record = add_dead(mgr, "held")
    taken = paths.session_dir("held")
    taken.mkdir(parents=True)
    (taken / "output.log").write_text("x\n", encoding="utf-8")

    async def run():
        return mgr.archive("held")

    assert asyncio.run(run()).archived_at
    assert taken.is_dir()
    event = [e for e in mgr.events.rows(record) if e["kind"] == "archive"]
    assert event and event[-1]["details"]["cleaned"] is False


def test_the_boot_sweep_removes_trees_an_earlier_daemon_left_in_the_trash(home):
    # A daemon that ends before the worker deletes a moved tree leaves it in
    # sessions-trash, and nothing else removes it (claunch-4p0st.1.1.1.1).
    # The boot sweep removes what other processes moved there and skips the
    # entries this process moved: their deletion is still running.
    import os

    from claude_launcher.daemon.manager import sweep_sessions_trash

    root = paths.sessions_trash_root()
    left = root / "gone.dot.ted.4242.17"
    (left / "scratch").mkdir(parents=True)
    (left / "scratch" / "a.txt").write_text("x", encoding="utf-8")
    odd = root / "not-a-moved-name"
    odd.mkdir()
    stray = root / "stray.txt"
    stray.write_text("x", encoding="utf-8")
    mine = root / f"busy.{os.getpid()}.99"
    (mine / "scratch").mkdir(parents=True)

    removed = sweep_sessions_trash()

    assert sorted(p.name for p in removed) == sorted(
        [left.name, odd.name, stray.name]
    )
    assert not left.exists() and not odd.exists() and not stray.exists()
    assert mine.is_dir(), "a tree this process is still deleting was swept"


def test_the_boot_sweep_answers_a_missing_trash_with_nothing(home):
    from claude_launcher.daemon.manager import sweep_sessions_trash

    assert not paths.sessions_trash_root().exists()
    assert sweep_sessions_trash() == []


def test_the_boot_runs_the_trash_sweep_off_the_event_loop(home, monkeypatch):
    import threading

    from claude_launcher.daemon import __main__ as main_mod
    from claude_launcher.daemon import manager as manager_mod

    seen: list = []
    monkeypatch.setattr(
        manager_mod, "sweep_sessions_trash",
        lambda: seen.append(threading.get_ident()) or [],
    )

    async def run():
        loop_thread = threading.get_ident()
        await main_mod._start_trash_sweep()
        return loop_thread

    loop_thread = asyncio.run(run())
    assert seen, "the boot never swept the trash"
    assert seen[0] != loop_thread, "the trash was swept on the event loop's thread"
