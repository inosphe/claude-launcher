"""Re-briefing: the composition, the task record that feeds it, and its doors.

The unit half exercises :func:`rebrief.compose` against staged (never
started) sessions — a mesh join and a cflow run both key on the registered
name, so nothing here needs a PTY. The API half spins the real app up once
and walks the two verbs plus the task-recording paths (create and spawn),
which is the wiring a client cannot get right on its own.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from dataclasses import replace

import pytest

from claude_launcher import lineage, profile, store
from claude_launcher.cflow import engine as cflow_engine
from claude_launcher.daemon import rebrief
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import ManagerError, SessionManager
from claude_launcher.daemon.mesh import MeshManager

CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)

BEARER = {"Authorization": "Bearer sekrit"}

LINEAR = """
name: linear
steps:
  one:
    instructions: do one
    done_when: the diff is committed
    next: two
  two:
    instructions: do two
"""


def _register_py_harness():
    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


# --------------------------------------------------------------------------- #
# compose
# --------------------------------------------------------------------------- #
def _staged_compose(mgr, mm, *sdefs, target=None, arrange=None) -> str:
    """Stage ``sdefs`` and compose for ``target`` (default: the last one).

    Inside one event loop, because a :class:`Session` builds asyncio
    primitives at construction — staging needs a running loop even though the
    harness never starts.
    """

    async def scenario() -> str:
        for sdef in sdefs:
            mgr.stage(sdef)
        if arrange is not None:
            await arrange()
        return rebrief.compose(
            target or sdefs[-1].name, manager=mgr, mesh_mgr=mm
        )

    return asyncio.run(scenario())


def test_a_bare_session_has_nothing_to_be_told(home, tmp_path):
    """No mesh, no run, no kin, no task -> "" — so the SessionStart hook
    prints nothing and a bare session's /clear stays as quiet as ever."""
    _register_py_harness()
    mgr = _manager()
    mm = MeshManager(mgr)
    block = _staged_compose(
        mgr, mm, SessionDef(name="solo", harness="py", cwd=str(tmp_path))
    )
    assert block == ""


def test_an_unknown_session_is_refused(home):
    mgr = _manager()
    mm = MeshManager(mgr)
    with pytest.raises(ManagerError):
        rebrief.compose("ghost", manager=mgr, mesh_mgr=mm)


def test_compose_restates_parent_mesh_and_task(home, tmp_path):
    """The three sections that carry the onboarding's derived half: who is
    waiting (with the reply command filled in), the live mesh briefing, and
    the recorded opening task."""
    _register_py_harness()
    mgr = _manager()
    mm = MeshManager(mgr)

    async def joins():
        mm.create("team")
        with mm.defer_briefing("boss"):
            await mm.join("team", "boss", handle="boss")
        with mm.defer_briefing("w1"):
            await mm.join("team", "w1", handle="w1")

    block = _staged_compose(
        mgr, mm,
        SessionDef(name="boss", harness="py", cwd=str(tmp_path)),
        SessionDef(
            name="w1", harness="py", cwd=str(tmp_path),
            parent="boss", task="build the widget",
        ),
        arrange=joins,
    )
    assert "session: w1" in block
    assert "parent: boss" in block
    assert 'claunch mesh send team boss "..."' in block
    assert "mesh: team" in block  # the live join briefing, reused verbatim
    assert "build the widget" in block
    # pointer style: the task record is restated, never replayed as a turn
    assert "as recorded at creation" in block


def test_compose_names_the_run_this_session_drives(home, tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    proj = tmp_path / "proj"
    (proj / ".claunch" / "workflows").mkdir(parents=True)
    (proj / ".claunch" / "workflows" / "linear.yaml").write_text(
        LINEAR, encoding="utf-8"
    )
    _register_py_harness()
    mgr = _manager()
    mm = MeshManager(mgr)
    cflow_engine.start("linear", cwd=str(proj), scope="w1")
    block = _staged_compose(
        mgr, mm, SessionDef(name="w1", harness="py", cwd=str(proj))
    )
    assert "workflow: linear" in block
    assert "scope: w1" in block
    # the protocol pointer, not the state: status is fetched at read time
    assert "cflow 'status' tool" in block
    # ...with one exception, and it is the line a resuming agent needs
    # most: whether the step it is being handed back is nearly done.
    # The step BODY still stays behind the pointer.
    assert "done when: the diff is committed" in block
    assert "do one" not in block


def test_a_long_task_is_cut_not_dumped(home, tmp_path):
    _register_py_harness()
    mgr = _manager()
    mm = MeshManager(mgr)
    block = _staged_compose(
        mgr, mm,
        SessionDef(
            name="w1", harness="py", cwd=str(tmp_path),
            task="x" * (rebrief.TASK_LIMIT + 500),
        ),
    )
    assert "task cut for the re-briefing" in block
    assert len(block) < rebrief.TASK_LIMIT + 1000


# --------------------------------------------------------------------------- #
# content ids: what is addressable, what is merely recallable, and the pull
# --------------------------------------------------------------------------- #
def test_the_task_rides_with_its_id_and_the_id_names_the_uncut_text(
    home, tmp_path
):
    """The id is printed next to the prose, never on its own, because the
    check it exists for is "is this id attached to text in my context?".
    And it digests the WHOLE task, so the block's own cut does not change
    it -- which is exactly what makes recalling it worth a turn."""
    _register_py_harness()
    mgr = _manager()
    mm = MeshManager(mgr)
    task = "count the beans. " * 200          # comfortably past TASK_LIMIT
    block = _staged_compose(
        mgr, mm,
        SessionDef(name="w1", harness="py", cwd=str(tmp_path), task=task),
    )
    ident = rebrief.block_digest(task)
    assert f"text id: {ident}" in block
    assert "task cut for the re-briefing" in block       # the copy IS cut
    # ...and the id survived the cut: it is the uncut task's digest, not the
    # printed excerpt's.
    assert ident != rebrief.block_digest(block.split("text id: ")[1])

    found = rebrief.recall("w1", ident, manager=mgr, mesh_mgr=mm)
    assert found["status"] == "recalled"
    assert found["kind"] == "task"
    assert found["text"] == task.strip()                 # whole, not excerpt


def test_a_stale_id_is_told_so_and_never_served_the_nearest_thing(
    home, tmp_path
):
    """The one answer a recall must not give is a plausible substitute: a
    stance the mesh has replaced is precisely what an agent must stop acting
    from."""
    _register_py_harness()
    mgr = _manager()
    mm = MeshManager(mgr)

    async def scenario():
        mgr.stage(
            SessionDef(name="w1", harness="py", cwd=str(tmp_path), task="dig")
        )
        return rebrief.recall("w1", "ffffffffffff", manager=mgr, mesh_mgr=mm)

    found = asyncio.run(scenario())
    assert found["status"] == "stale_id"
    assert "text" not in found
    assert [row["kind"] for row in found["current"]] == ["task"]
    assert "do not go on acting from what you remember" in found["note"]


def test_a_recall_needs_an_id_at_all(home, tmp_path):
    _register_py_harness()
    mgr = _manager()
    mm = MeshManager(mgr)
    found = rebrief.recall("w1", "  ", manager=mgr, mesh_mgr=mm)
    assert found["status"] == "error"


def test_a_legacy_session_role_does_not_hide_the_mesh_stance(
    home, tmp_path
):
    """Persisted SessionDef.role is compatibility data; every local mesh
    membership receives the same stance text and id through its briefing."""
    _register_py_harness()
    mgr = _manager()
    mm = MeshManager(mgr)

    async def joins():
        mm.create("team")
        with mm.defer_briefing("w1"):
            # A local membership always receives this role's text and id.
            await mm.join("team", "w1", handle="w1", role="worker")

    async def scenario():
        mgr.stage(SessionDef(name="w1", harness="py", cwd=str(tmp_path), task="dig"))
        sess = mgr.get("w1")
        sess.sdef = replace(sess.sdef, role="worker")
        await joins()
        return (
            rebrief.addressable("w1", manager=mgr, mesh_mgr=mm),
            rebrief.given_ids("w1", manager=mgr, mesh_mgr=mm),
            rebrief.compose("w1", manager=mgr, mesh_mgr=mm),
        )

    known, named, block = asyncio.run(scenario())
    stance = [d for d, e in known.items() if e["kind"].startswith("stance")]
    assert stance, known
    ident = stance[0]
    # Addressable and named: the common briefing delivered both text and id.
    assert rebrief.recall(
        "w1", ident, manager=mgr, mesh_mgr=mm
    )["status"] == "recalled"
    assert ident in [d for d, _ in named]
    assert f"[text id: {ident}]" in block
    assert {k for _, k in named} == {"stance (team)", "task"}


def test_a_stance_the_session_does_not_carry_is_pasted_with_its_id(
    home, tmp_path
):
    """The mirror case: no role on the session, so the briefing's paste is
    the only copy the agent will ever get -- and the id rides on it."""
    _register_py_harness()
    mgr = _manager()
    mm = MeshManager(mgr)

    async def scenario():
        mgr.stage(SessionDef(name="w1", harness="py", cwd=str(tmp_path)))
        mm.create("team")
        with mm.defer_briefing("w1"):
            await mm.join("team", "w1", handle="w1", role="worker")
        return (
            rebrief.given_ids("w1", manager=mgr, mesh_mgr=mm),
            rebrief.compose("w1", manager=mgr, mesh_mgr=mm),
        )

    named, block = asyncio.run(scenario())
    assert [k for _, k in named] == ["stance (team)"]
    ident = named[0][0]
    assert f"[text id: {ident}]" in block
    # And it is the canonical stance's id, so a recall answers with the whole
    # text even where _INLINE_STANCE cut the pasted copy.
    found = rebrief.recall("w1", ident, manager=mgr, mesh_mgr=mm)
    assert found["status"] == "recalled"
    assert found["kind"] == "stance (team)"


# --------------------------------------------------------------------------- #
# the API doors, and the task record end to end
# --------------------------------------------------------------------------- #
def test_the_api_composes_and_delivers(home, tmp_path):
    _register_py_harness()
    mgr = _manager()
    mm = MeshManager(mgr, settle=0.05)

    async def scenario():
        from aiohttp.test_utils import TestClient, TestServer

        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/api/sessions", headers=BEARER,
                json={
                    "name": "root", "profile": "py", "cwd": str(tmp_path),
                    "task": "count the beans",
                },
            )
            assert resp.status == 201, await resp.text()
            # The task was recorded at creation, so the rebrief can restate it.
            resp = await client.get("/api/sessions/root/rebrief", headers=BEARER)
            body = await resp.json()
            assert "session: root" in body["block"]
            assert "count the beans" in body["block"]
            # The spawn path records the child's task the same way.
            resp = await client.post(
                "/api/sessions/root/children", headers=BEARER,
                json={"name": "kid", "task": "carry the beans", "mesh": "-"},
            )
            assert resp.status == 201, await resp.text()
            assert mgr.get("kid").sdef.task == "carry the beans"
            # POST is the operator's push: same text, typed into the terminal.
            resp = await client.post("/api/sessions/kid/rebrief", headers=BEARER)
            body = await resp.json()
            assert body["ok"] is True
            assert body["empty"] is False
            # ?id= is the narrow door: one addressed block, by the id the
            # briefing printed beside it. GET only -- a pull is the asking
            # agent's own turn, not something to type at somebody.
            ident = rebrief.block_digest("carry the beans")
            resp = await client.get(
                f"/api/sessions/kid/rebrief?id={ident}", headers=BEARER
            )
            body = await resp.json()
            assert body["status"] == "recalled"
            assert body["kind"] == "task"
            assert body["text"] == "carry the beans"
            assert "block" not in body          # the block is the other door
            resp = await client.get(
                "/api/sessions/kid/rebrief?id=ffffffffffff", headers=BEARER
            )
            assert (await resp.json())["status"] == "stale_id"
            # and an unknown session is refused, exactly as the whole-block
            # door refuses it -- the narrow door does not become a way to
            # ask about sessions that are not there.
            resp = await client.get(
                f"/api/sessions/ghost/rebrief?id={ident}", headers=BEARER
            )
            assert resp.status == 400
        finally:
            for name in ("kid", "root"):
                try:
                    mgr.kill(name, force=True)
                except Exception:
                    pass
            await client.close()

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# the hook's own failure: an unreachable daemon must not cost the block
# --------------------------------------------------------------------------- #
def test_an_unreachable_daemon_answers_on_stdout_not_stderr(
    home, monkeypatch, capsys
):
    """The hook fires once, at the moment the context was lost.

    Before: ``ensure_running`` raised, the CLI printed ``error: ...`` on
    stderr and exited 1, and stdout — the half claude reads back into context
    — was empty. The session came out of its compaction with no re-briefing
    and no idea that it was missing one. Observed once in the wild: s167,
    2026-08-26T13:19:27Z, "daemon did not come up within 15s", 21s after its
    compaction (daemon.log agrees at 22:19:27 KST, a spawned daemon losing the
    singleton lock).
    """
    from claude_launcher import cli_sessions
    from claude_launcher.daemon_client import DaemonClientError

    monkeypatch.setenv("CLAUNCH_SESSION", "s9")

    def down(*a, **kw):
        raise DaemonClientError("daemon did not come up within 15s")

    monkeypatch.setattr(cli_sessions.daemon_client, "ensure_running", down)
    rc = cli_sessions._cmd_rebrief(argparse.Namespace(session=None))
    out, err = capsys.readouterr()

    assert rc == 0  # a non-blocking hook; failing it un-compacts nothing
    assert "claunch rebrief: unavailable" in out
    assert "daemon did not come up within 15s" in out
    assert "claunch rebrief" in out  # the command that recovers it
    assert out.strip()  # the part that matters is never on stderr alone
    assert "unavailable" not in err


def test_the_unavailable_block_states_what_is_missing_without_guessing_it(home):
    """It names the sections it could not fetch and stops there.

    Every one of them is read from the daemon, and the daemon is what failed.
    A block that filled them in from the environment would hand the agent
    stale answers it cannot tell from fresh ones — which is worse than the
    gap, because the gap is visible.
    """
    from claude_launcher import cli_sessions

    block = cli_sessions._rebrief_unavailable("s9", Exception("no daemon"))
    assert "session: s9" in block
    for missing in ("mesh", "cflow run", "parent", "opening task"):
        assert missing in block
    assert block.startswith("---") and block.rstrip().endswith("---")


def test_an_unreachable_daemon_points_at_the_command_that_was_actually_run(
    home, monkeypatch, capsys
):
    """After ``--id``, the recovery line has to name ``--id``.

    The whole-briefing form tells the caller to run ``claunch rebrief`` again
    because "it is the same command". For a session that called with an id
    that sentence is wrong twice: it is a different command, and a caller
    following it literally gets the whole briefing back without the one block
    it came for. That left the ``--id`` caller with a visible error and no
    visible way out -- half of what this branch exists to give it.
    """
    from claude_launcher import cli_sessions
    from claude_launcher.daemon_client import DaemonClientError

    monkeypatch.setenv("CLAUNCH_SESSION", "s9")

    def down(*a, **kw):
        raise DaemonClientError("daemon did not come up within 15s")

    monkeypatch.setattr(cli_sessions.daemon_client, "ensure_running", down)
    rc = cli_sessions._cmd_rebrief(
        argparse.Namespace(session=None, id="a3f9c2b10de4")
    )
    out, err = capsys.readouterr()

    assert rc == 0  # still a hook; failing it un-compacts nothing
    assert "claunch rebrief --id a3f9c2b10de4" in out
    # ...and not the sentence written for the other caller, which would send
    # this one off to fetch the whole briefing instead of its block.
    assert "it is the same command" not in out
    assert "who is reachable on your mesh" not in out
    # 'could not reach the daemon' and 'no such id' stay distinguishable, and
    # this block says which one it is by naming where the other one arrives.
    assert "exit 1" in out
    assert not err  # the half claude reads back is stdout


def test_the_two_unavailable_forms_name_different_missing_things(home):
    """One caller lost the whole briefing, the other lost one block.

    Both reach this branch through the same failure, so nothing but the
    argument tells them apart. Naming the whole briefing at a caller that
    asked for one id overstates what is gone.
    """
    from claude_launcher import cli_sessions

    whole = cli_sessions._rebrief_unavailable("s9", Exception("no daemon"))
    one = cli_sessions._rebrief_unavailable(
        "s9", Exception("no daemon"), "c0ffee123456"
    )

    assert "opening task" in whole and "opening task" not in one
    assert "c0ffee123456" in one and "c0ffee123456" not in whole
    assert "[text id: c0ffee123456]" in one.splitlines()[1]
    for block in (whole, one):
        assert block.startswith("---") and block.rstrip().endswith("---")
        assert "no daemon" in block  # the cause survives either way


def test_a_page_long_completion_test_is_capped(home, tmp_path, monkeypatch):
    """``done_when`` is a sentence by design; the cap is for the one that
    isn't, so a runaway workflow cannot crowd out the sections nothing else
    can serve."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    proj = tmp_path / "proj"
    (proj / ".claunch" / "workflows").mkdir(parents=True)
    (proj / ".claunch" / "workflows" / "wordy.yaml").write_text(
        "name: wordy\nsteps:\n  one:\n    instructions: do one\n"
        "    done_when: >\n      " + ("every last box is ticked. " * 60) + "\n",
        encoding="utf-8",
    )
    _register_py_harness()
    mgr = _manager()
    mm = MeshManager(mgr)
    cflow_engine.start("wordy", cwd=str(proj), scope="w1")
    block = _staged_compose(
        mgr, mm, SessionDef(name="w1", harness="py", cwd=str(proj))
    )
    assert "'status' has it whole" in block
    line = [ln for ln in block.splitlines() if ln.startswith("done when: ")][0]
    assert len(line) < rebrief.DONE_WHEN_LIMIT + 80
# --------------------------------------------------------------------------- #
# the hook reports which conversation the session is on (a /clear moved it)
# --------------------------------------------------------------------------- #
def test_the_conversation_endpoint_repins_and_persists(home, tmp_path):
    _register_py_harness()
    mgr = _manager()

    async def scenario():
        from aiohttp.test_utils import TestClient, TestServer

        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/api/sessions", headers=BEARER,
                json={
                    "name": "s1", "profile": "py", "cwd": str(tmp_path),
                    "conversation_id": "old-id",
                },
            )
            assert resp.status == 201, await resp.text()

            # Missing id is a 400, unknown session a 404.
            resp = await client.post(
                "/api/sessions/s1/conversation", headers=BEARER, json={})
            assert resp.status == 400
            resp = await client.post(
                "/api/sessions/nobody/conversation", headers=BEARER,
                json={"conversation_id": "x"})
            assert resp.status == 404

            # Reporting the pinned id changes nothing.
            resp = await client.post(
                "/api/sessions/s1/conversation", headers=BEARER,
                json={"conversation_id": "old-id", "source": "compact"})
            body = await resp.json()
            assert body["changed"] is False

            # Reporting the id /clear minted moves the pin and persists it.
            resp = await client.post(
                "/api/sessions/s1/conversation", headers=BEARER,
                json={"conversation_id": "new-id", "source": "clear"})
            body = await resp.json()
            assert body["ok"] is True and body["changed"] is True
            assert mgr.get("s1").sdef.conversation_id == "new-id"
            from claude_launcher.daemon import db

            mgr.flush_persist()  # the registry write runs off the loop (claunch-4p0st.4)
            entries = db.open_default().load_all()
            assert entries[0]["def"]["conversation_id"] == "new-id"
        finally:
            await client.close()
        await mgr.shutdown_all()

    asyncio.run(scenario())


def test_the_hook_posts_the_session_id_claude_handed_it(home, monkeypatch, capsys):
    """``claunch rebrief`` reads the hook payload's stdin and reports the id.

    Before: the hook never read stdin, so a /clear left the daemon pinned to
    the conversation the session had just left. Measured payload (2026-09-15):
    session_id, transcript_path, cwd, hook_event_name, source.
    """
    import io
    import json

    from claude_launcher import cli_sessions

    calls = []

    class FakeClient:
        def get(self, path, **kw):
            calls.append(("GET", path))
            return {"block": "---\nbriefing\n---"}

        def post(self, path, body=None, **kw):
            calls.append(("POST", path, body))
            return {"ok": True, "changed": True}

    monkeypatch.setenv("CLAUNCH_SESSION", "s9")
    monkeypatch.setattr(
        cli_sessions.daemon_client, "ensure_running", lambda: FakeClient())
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "session_id": "new-id",
        "transcript_path": "C:/p/new-id.jsonl",
        "cwd": "F:/works",
        "hook_event_name": "SessionStart",
        "source": "clear",
    })))

    rc = cli_sessions._cmd_rebrief(argparse.Namespace(session=None, id=""))
    out, err = capsys.readouterr()

    assert rc == 0
    assert ("POST", "/api/sessions/s9/conversation", {
        "conversation_id": "new-id",
        "source": "clear",
        "transcript_path": "C:/p/new-id.jsonl",
    }) in calls
    # The pin report rides ahead of the briefing fetch.
    assert calls[0][0] == "POST"
    assert "briefing" in out


def test_the_hook_survives_a_missing_or_foreign_stdin(home, monkeypatch, capsys):
    """A human's bare run, a piped nothing, and piped junk all still rebrief."""
    import io

    from claude_launcher import cli_sessions

    calls = []

    class FakeClient:
        def get(self, path, **kw):
            return {"block": ""}

        def post(self, path, body=None, **kw):
            calls.append(path)
            return {"ok": True}

    monkeypatch.setenv("CLAUNCH_SESSION", "s9")
    monkeypatch.setattr(
        cli_sessions.daemon_client, "ensure_running", lambda: FakeClient())

    for stdin in (io.StringIO(""), io.StringIO("not json"),
                  io.StringIO('{"hook_event_name": "PreToolUse"}')):
        monkeypatch.setattr("sys.stdin", stdin)
        rc = cli_sessions._cmd_rebrief(argparse.Namespace(session=None, id=""))
        assert rc == 0
    assert calls == []  # nothing here was a SessionStart report


# --------------------------------------------------------------------------- #
# mcp- prompt packs, loaded on demand (claunch-6esft)
# --------------------------------------------------------------------------- #
def test_an_unticked_mcp_pack_loads_with_the_id_an_opening_would_carry(
    home, tmp_path
):
    """A session created without mcp-qa loads it when it first uses qa_*,
    under the same text id a ticked opening would have printed beside it."""
    from claude_launcher import prompt_packs

    _register_py_harness()
    mgr = _manager()

    async def scenario():
        mgr.stage(SessionDef(name="w1", harness="py", cwd=str(tmp_path)))
        return rebrief.load_pack("w1", "mcp-qa", manager=mgr)

    found = asyncio.run(scenario())
    body = prompt_packs.shipped("mcp-qa").body
    assert found["status"] == "loaded"
    assert found["pack"] == "mcp-qa"
    assert found["given"] is False
    assert found["source"] == prompt_packs.PACKAGE
    assert found["id"] == prompt_packs.text_id(body)
    assert "loaded on demand through rebrief" in found["text"]
    assert f"text id: {found['id']}" in found["text"]
    assert body in found["text"]


def test_a_ticked_mcp_pack_loads_too_and_says_it_was_given(home, tmp_path):
    from claude_launcher import prompt_packs

    _register_py_harness()
    mgr = _manager()
    body = prompt_packs.shipped("mcp-threads").body

    async def scenario():
        mgr.stage(SessionDef(
            name="w1", harness="py", cwd=str(tmp_path),
            prompt_packs=[{"id": "mcp-threads", "text": body, "source": "package"}],
        ))
        return rebrief.load_pack("w1", "mcp-threads", manager=mgr)

    found = asyncio.run(scenario())
    assert found["status"] == "loaded" and found["given"] is True


def test_the_workspace_copy_of_an_mcp_pack_is_the_one_loaded(home, tmp_path):
    from claude_launcher import prompt_packs, workspaces

    ws = tmp_path / "proj"
    ws.mkdir()
    workspaces.add(str(ws), "proj")
    prompt_packs.install(ws, "mcp-sim")
    path = prompt_packs.install_dir(ws) / "mcp-sim.md"
    path.write_text(path.read_text(encoding="utf-8") + "\nlocal rule\n", encoding="utf-8")
    _register_py_harness()
    mgr = _manager()

    async def scenario():
        mgr.stage(SessionDef(name="w1", harness="py", cwd=str(ws)))
        return rebrief.load_pack("w1", "mcp-sim", manager=mgr)

    found = asyncio.run(scenario())
    assert found["source"] == prompt_packs.WORKSPACE
    assert "local rule" in found["text"]
    assert "file: .claunch/prompts/mcp-sim.md" in found["text"]


def test_only_mcp_packs_load_through_rebrief(home, tmp_path):
    """Other packs are an opening's (the agent has them) or a person's to
    send (retrospective); rebrief names what does load instead."""
    _register_py_harness()
    mgr = _manager()

    async def scenario():
        mgr.stage(SessionDef(name="w1", harness="py", cwd=str(tmp_path)))
        return [
            rebrief.load_pack("w1", pid, manager=mgr)
            for pid in ("beads", "retrospective", "mcp-nope", "../x")
        ]

    for found in asyncio.run(scenario()):
        assert found["status"] == "unknown_pack"
        assert "text" not in found
        assert {"mcp-qa", "mcp-sim", "mcp-threads"} <= set(found["loadable"])


def test_a_loaded_pack_is_recalled_by_its_id_or_its_name(home, tmp_path):
    """After a compaction the agent holds the id printed beside the pack (or
    just its name): either one brings the text back through 'id'."""
    from claude_launcher import prompt_packs

    _register_py_harness()
    mgr = _manager()
    mm = MeshManager(mgr)
    ident = prompt_packs.text_id(prompt_packs.shipped("mcp-qa").body)

    async def scenario():
        mgr.stage(SessionDef(name="w1", harness="py", cwd=str(tmp_path), task="dig"))
        return (
            rebrief.recall("w1", ident, manager=mgr, mesh_mgr=mm),
            rebrief.recall("w1", "mcp-qa", manager=mgr, mesh_mgr=mm),
        )

    by_id, by_name = asyncio.run(scenario())
    for found in (by_id, by_name):
        assert found["status"] == "loaded"
        assert found["pack"] == "mcp-qa" and found["id"] == ident


def test_the_api_and_the_mcp_tool_load_a_pack(home, tmp_path, monkeypatch):
    from claude_launcher import mesh_mcp

    _register_py_harness()
    mgr = _manager()
    mm = MeshManager(mgr, settle=0.05)

    async def scenario():
        from aiohttp.test_utils import TestClient, TestServer

        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/api/sessions", headers=BEARER,
                json={"name": "root", "profile": "py", "cwd": str(tmp_path),
                      "prompt_packs": []},
            )
            assert resp.status == 201, await resp.text()
            resp = await client.get(
                "/api/sessions/root/rebrief?pack=mcp-threads", headers=BEARER
            )
            body = await resp.json()
            assert body["status"] == "loaded" and body["pack"] == "mcp-threads"
            resp = await client.get(
                "/api/sessions/root/rebrief?pack=beads", headers=BEARER
            )
            assert (await resp.json())["status"] == "unknown_pack"
            resp = await client.get(
                "/api/sessions/ghost/rebrief?pack=mcp-qa", headers=BEARER
            )
            assert resp.status == 400
        finally:
            try:
                mgr.kill("root", force=True)
            except Exception:
                pass
            await client.close()

    asyncio.run(scenario())

    # The MCP tool sends 'pack' to that door.
    asked = []

    class FakeClient:
        def get(self, path):
            asked.append(path)
            return {"status": "loaded"}

    monkeypatch.setenv("CLAUNCH_SESSION", "s9")
    monkeypatch.setattr(mesh_mcp, "_client", lambda: FakeClient())
    mesh_mcp.call_tool("rebrief", {"pack": "mcp-qa"})
    assert asked == ["/api/sessions/s9/rebrief?pack=mcp-qa"]
    tool = next(t for t in mesh_mcp.TOOLS if t["name"] == "rebrief")
    assert "pack" in tool["inputSchema"]["properties"]


def test_the_cli_prints_a_loaded_pack_and_refuses_an_unknown_one(
    home, monkeypatch, capsys
):
    from claude_launcher import cli_sessions

    replies = {
        "mcp-qa": {"status": "loaded", "text": "# claunch prompt pack: mcp-qa"},
        "beads": {"status": "unknown_pack", "note": "beads is not", "loadable": ["mcp-qa"]},
    }

    class FakeClient:
        def get(self, path):
            return replies[path.rsplit("=", 1)[1]]

    monkeypatch.setenv("CLAUNCH_SESSION", "s9")
    monkeypatch.setattr(cli_sessions.daemon_client, "ensure_running", lambda: FakeClient())
    assert cli_sessions._cmd_rebrief(argparse.Namespace(session=None, pack="mcp-qa")) == 0
    assert "# claunch prompt pack: mcp-qa" in capsys.readouterr().out
    assert cli_sessions._cmd_rebrief(argparse.Namespace(session=None, pack="beads")) == 1
    err = capsys.readouterr().err
    assert "beads is not" in err and "mcp-qa" in err
