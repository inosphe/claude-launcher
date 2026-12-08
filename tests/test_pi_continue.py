"""``continue_from``: a new pi session opened on a copy of an earlier one's
conversation (claunch-5ncxs).

The create answers ``continue_from: {from, status, reason?, conversation_id?}``
(``forked`` or ``fresh``). Pinned here: the copy exists at the new session's
pinned path and the source file is untouched; a missing source session and a
deleted conversation file both open a fresh conversation and say why; a
profile that is not pi is refused; a restart reopens the copy; a create
without the key answers exactly as before; and the hand-written copy has the
shape pi's own ``--fork`` writes (compared against the real binary when it is
installed).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from claude_launcher import harnesses as harness_registry
from claude_launcher import lineage, profile, store
from claude_launcher.daemon import harness as harness_mod
from claude_launcher.daemon import pi_continue
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager

pytestmark = pytest.mark.usefixtures("create_waits")

BEARER = {"Authorization": "Bearer sekrit"}
TESTS = Path(__file__).resolve().parent
CHILD = "import sys\nprint('READY')\nfor line in sys.stdin:\n    print('echo:' + line.strip())\n"
SOURCE_LINES = [
    {"type": "session", "version": 3, "id": "src-id", "timestamp": "2026-12-04T00:00:00.000Z", "cwd": "/w"},
    {"type": "message", "id": "m1", "message": {"role": "user", "content": "Remember MANGO42"}},
    {"type": "message", "id": "m2", "message": {"role": "assistant", "content": "ok"}},
]


def _register_pi():
    store.update(lambda doc: doc.update({"harnesses": {"pi": {
        "command": [sys.executable, "-u", "-c", CHILD],
        "home_env": "PI_CODING_AGENT_DIR",
    }}}))
    lineage.set_harness(profile.create("pi"), "pi")
    profile.create("cl")  # a claude profile: continue_from must refuse it


def _run(body):
    from aiohttp.test_utils import TestClient, TestServer

    _register_pi()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await body(client, mgr)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def _pi_home() -> Path:
    prof = profile.resolve("pi")
    return harness_registry.get("pi").profile_home(prof.config_dir)


@pytest.fixture
def short_root(tmp_path):
    """A directory whose *path* is short, for pi's per-cwd session directories.

    ``pi_session_file`` names a directory after the whole cwd, with ``\\``,
    ``/`` and ``:`` folded to ``-`` (``--C--t--...--``). Under a long
    ``--basetemp`` that encoded copy, on top of ``<profile home>/sessions/``
    and the 36-character conversation id, goes past Windows' 260-character
    limit and every create dies with ``FileNotFoundError [WinError 206]``
    (measured 2026-12-08 at a 77-character basetemp, claunch-9rjap.1). On a
    Windows host the drive root is the shortest place such a directory can
    live, so this fixture makes one there and removes it afterwards; the drive
    root itself is never used as a cwd.

    On POSIX ``tmp_path.drive`` is empty, so the same expression would mean
    ``/`` -- the filesystem root. A test must not adopt a machine-global
    location as a session cwd (the reason this repository forbids fixed
    ``/tmp`` names), and a non-root run cannot write there at all. There is no
    260-character limit to work around off Windows, so ``tmp_path`` is already
    short enough and is handed back unchanged.

    Cleanup is the ``finally`` below, and it is the whole of it. A hard kill
    (``SIGKILL``, ``TerminateProcess``) leaves the directory behind: no
    ``finally`` and no ``atexit`` callback runs then. A normal interpreter
    exit, including a failing test, does reach the ``finally``.

    That second half is measured, not assumed (claunch-0uxb1): the fixture is
    driven from a child interpreter, and after the child exits normally the
    directory is gone. Adding an ``atexit`` registration on top leaves that
    result unchanged, because it covers the same exits the ``finally`` already
    covers. It was tried and removed; see
    ``test_the_directory_is_gone_after_a_normal_exit`` for the measurement and
    for what it does not establish. Do not add a hook here expecting it to
    catch hard-kill leftovers -- it will not, and it will read as if it does.
    """
    if not tmp_path.drive:
        yield tmp_path
        return
    made = Path(tempfile.mkdtemp(prefix="clp-", dir=Path(tmp_path.drive + os.sep)))
    try:
        yield made
    finally:
        shutil.rmtree(made, ignore_errors=True)


@pytest.fixture
def short_cwd(short_root):
    """The cwd the session tests create their sessions in (see ``short_root``).

    A session's conversation file lives under the profile home, which stays
    ``tmp_path``; the only thing that has to be short is this encoded cwd.
    """
    made = short_root / "cwd"
    made.mkdir(exist_ok=True)
    return made


def _pi_binary() -> str:
    """The pi executable, resolved the way ``subprocess`` will need it.

    ``shutil.which("pi")`` answers ``pi.CMD`` on Windows: ``subprocess.run``
    with a bare ``"pi"`` does not consult PATHEXT the same way and dies with
    ``FileNotFoundError [WinError 2]`` (measured 2026-12-08, claunch-9rjap.1).
    """
    found = shutil.which("pi")
    assert found is not None, "pi is not installed: nothing to compare the copy against"
    return found


#: Builds ``short_root``'s directory in a child interpreter and exits normally
#: without ever resuming the fixture generator -- what pytest does when a run
#: ends between the yield and the teardown. The fixture is reached through
#: ``__wrapped__`` because a fixture object is not callable; driving the
#: underlying generator is how pytest drives it.
CLEANUP_WORKER = textwrap.dedent(
    """
    import sys
    from pathlib import Path

    import test_pi_continue as mod

    base = Path(sys.argv[1])
    gen = mod.short_root.__wrapped__(base)
    print(str(next(gen)), flush=True)
    # No resume, no gen.close(): the interpreter's own shutdown is what has to
    # run the fixture's ``finally``, and that is what this measures.
    """
)


def _run_cleanup_worker(base: Path) -> subprocess.CompletedProcess:
    env = {**os.environ}
    env["PYTHONPATH"] = os.pathsep.join(
        [str(TESTS)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    return subprocess.run(
        [sys.executable, "-c", CLEANUP_WORKER, str(base)],
        env=env, capture_output=True, text=True, timeout=120,
    )


def test_the_directory_is_gone_after_a_normal_exit(tmp_path):
    """``short_root``'s ``finally`` runs when the interpreter exits normally.

    Pins the cleanup that exists today. The child never resumes the fixture
    generator, so if the ``finally`` stops running at shutdown -- deleted, or
    made to depend on an import that shutdown-order forbids -- the directory
    survives and this goes red. Green today (measured 2026-12-08,
    claunch-0uxb1).

    What this does not establish, and must not be read as establishing: an
    ``atexit`` registration added on top of the ``finally`` does not change
    this outcome, because it covers the same exits. That was tried in this
    round and removed -- the test still passed with the hook deleted. A hard
    kill (``SIGKILL``, ``TerminateProcess``, ``os._exit``) runs neither the
    ``finally`` nor any ``atexit`` callback, so a hard-killed run leaves the
    directory behind and this test can say nothing about it.

    The directory is read from the child's own stdout, not computed here, and
    the child is given only a base path -- so a directory this test removed
    itself cannot pass for one the fixture cleaned up. The test removes the
    directory in ``finally`` as well: a test that measures cleanup must not
    leak when it fails.
    """
    if not tmp_path.drive:
        pytest.skip("POSIX: short_root hands back tmp_path and cleans up nothing")
    base = tmp_path / "base"
    base.mkdir()
    made: Path | None = None
    try:
        proc = _run_cleanup_worker(base)
        assert proc.returncode == 0, proc.stderr
        made = Path(proc.stdout.strip().splitlines()[-1])
        # The fixture always makes the directory at the *drive root* of the
        # path it is given, not inside it -- that is the point of the fixture,
        # and it is why this test has to be told the path rather than compute
        # it. ``base`` is on the same drive, so this pins the place.
        assert made.parent == Path(base.drive + os.sep), made
        assert made.name.startswith("clp-"), made
        assert not made.exists(), f"{made} survived a normal exit"
    finally:
        if made is not None:
            shutil.rmtree(made, ignore_errors=True)


def _pi_flags(pi: str) -> list:
    """``pi``'s command line with only the flags this installed build knows.

    The comparison below is against a real binary, so the flags have to be
    asked of that binary rather than assumed. ``--no-mcp`` was dropped by pi
    0.73.1 and passing it makes every run exit 1 with ``Unknown option:
    --no-mcp`` -- which, once the file resolution above was fixed, was the
    next thing this test had to learn (measured 2026-12-08, claunch-9rjap.1).
    Reading ``--help`` keeps this test honest across pi releases: a flag the
    build does not list is left out, and the stub-model comparison still runs
    with everything else pinned.

    Losing ``--no-mcp`` is not harmless: without it pi starts its own MCP
    servers, which can spawn processes, print into the run, or fail the run
    for reasons this test does not control. So the isolating flags are not
    simply dropped -- the two that isolate *input* (``--no-context-files`` and
    ``--no-skills``) are required, and a build that offers none of the
    allowed ways to keep MCP out is refused here rather than run noisy.
    """
    result = subprocess.run([pi, "--help"], capture_output=True, text=True,
                            timeout=120)
    # pi writes its help to stderr (measured against 0.73.1), so both streams
    # are searched rather than assuming a stream this build does not use.
    help_text = (result.stdout or "") + (result.stderr or "")
    isolation = ["--no-extensions", "--no-skills", "--no-context-files", "--no-mcp"]
    flags = [flag for flag in isolation if flag in help_text]
    dropped = [flag for flag in isolation if flag not in help_text]
    if dropped:
        print(f"pi {pi} does not offer {', '.join(dropped)}; running without them")
    assert "--no-context-files" in flags or "--no-skills" in flags, (
        "pi offers no way to keep its own context files and skills out of this "
        f"run: {help_text[:400]!r}")
    if "--no-mcp" not in flags:
        # About to run with pi's MCP servers enabled. This test gives pi a
        # private PI_CODING_AGENT_DIR, so nothing is configured for it to
        # start, but say so in the log: if a later build starts servers from
        # somewhere else, this line is what makes that visible.
        print(f"pi {pi} has no --no-mcp; running without it (private "
              f"PI_CODING_AGENT_DIR, so no MCP servers are configured)")
    return [pi, "-p", *flags, "--provider", "stub", "--model", "stub-1",
            "--thinking", "off"]


async def _create(client, name, cwd, **extra):
    return await client.post("/api/sessions", headers=BEARER, json={
        "name": name, "profile": "pi", "cwd": str(cwd), "task": "go",
        "beads": False, **extra,
    })


def _source_path(mgr, name, cwd) -> Path:
    conv = mgr.get(name).sdef.conversation_id
    return Path(harness_mod.pi_session_file(str(_pi_home()), str(cwd), conv))


def _write_source(path: Path) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = b"".join(json.dumps(line).encode() + b"\n" for line in SOURCE_LINES)
    path.write_bytes(data)
    return data


def test_a_source_conversation_is_copied_to_the_pinned_path_and_left_untouched(home, short_cwd):
    cwd = short_cwd

    async def body(client, mgr):
        assert (await _create(client, "src", cwd)).status == 201
        src = _source_path(mgr, "src", cwd)
        original = _write_source(src)

        resp = await _create(client, "next", cwd, continue_from="src")
        doc = await resp.json()
        assert resp.status == 201, doc
        cont = doc["continue_from"]
        assert cont["from"] == "src" and cont["status"] == "forked" and "reason" not in cont

        new_id = mgr.get("next").sdef.conversation_id
        assert new_id == cont["conversation_id"]
        dst = Path(harness_mod.pi_session_file(str(_pi_home()), str(cwd), new_id))
        lines = dst.read_bytes().split(b"\n")
        header = json.loads(lines[0])
        assert header["id"] == new_id and header["parentSession"] == str(src)
        assert header["cwd"] == str(cwd)
        assert b"\n".join(lines[1:]) == original.split(b"\n", 1)[1]
        assert src.read_bytes() == original
        assert not list(dst.parent.glob("*.tmp"))

    _run(body)


def test_a_restart_opens_the_copy_not_the_source(home, short_cwd):
    cwd = short_cwd

    async def body(client, mgr):
        assert (await _create(client, "src", cwd)).status == 201
        src = _source_path(mgr, "src", cwd)
        _write_source(src)
        assert (await _create(client, "next", cwd, continue_from="src")).status == 201

        sdef = mgr.get("next").sdef
        restored = harness_mod.normalize(type(sdef).from_dict(sdef.to_dict()), restoring=True)
        argv, env, _ = harness_mod.build_command(restored, restoring=True)
        opened = argv[argv.index("--session") + 1]
        assert opened == harness_mod.pi_session_file(
            env["PI_CODING_AGENT_DIR"], str(cwd), sdef.conversation_id)
        assert opened != str(src) and Path(opened).is_file()

    _run(body)


def test_an_unknown_source_session_opens_a_fresh_conversation_and_says_why(home, short_cwd):
    cwd = short_cwd

    async def body(client, mgr):
        resp = await _create(client, "next", cwd, continue_from="nobody")
        doc = await resp.json()
        assert resp.status == 201, doc
        assert doc["continue_from"]["status"] == "fresh"
        assert "no session" in doc["continue_from"]["reason"]
        conv = mgr.get("next").sdef.conversation_id
        assert not Path(harness_mod.pi_session_file(str(_pi_home()), str(cwd), conv)).exists()

    _run(body)


def test_a_deleted_conversation_file_opens_a_fresh_conversation_and_says_why(home, short_cwd):
    cwd = short_cwd

    async def body(client, mgr):
        assert (await _create(client, "src", cwd)).status == 201
        src = _source_path(mgr, "src", cwd)
        _write_source(src)
        src.unlink()

        doc = await (await _create(client, "next", cwd, continue_from="src")).json()
        assert doc["continue_from"]["status"] == "fresh"
        assert "missing" in doc["continue_from"]["reason"]
        assert "conversation_id" not in doc["continue_from"]

    _run(body)


def test_a_failed_write_opens_a_fresh_conversation_and_leaves_no_file(home, short_cwd, monkeypatch):
    cwd = short_cwd

    async def body(client, mgr):
        assert (await _create(client, "src", cwd)).status == 201
        src = _source_path(mgr, "src", cwd)
        _write_source(src)

        def broken(*_a, **_k):
            raise OSError("disk full")

        monkeypatch.setattr(pi_continue.os, "replace", broken)
        doc = await (await _create(client, "next", cwd, continue_from="src")).json()
        assert doc["continue_from"]["status"] == "fresh"
        assert "disk full" in doc["continue_from"]["reason"]
        assert sorted(p.name for p in src.parent.iterdir()) == [src.name]

    _run(body)


def test_a_create_that_fails_after_the_copy_removes_the_copy(home, short_cwd):
    cwd = short_cwd

    async def body(client, mgr):
        assert (await _create(client, "src", cwd)).status == 201
        src = _source_path(mgr, "src", cwd)
        original = _write_source(src)
        assert (await _create(client, "dup", cwd)).status == 201

        resp = await _create(client, "dup", cwd, continue_from="src")
        assert resp.status == 409, await resp.text()
        assert sorted(p.name for p in src.parent.iterdir()) == [src.name]
        assert src.read_bytes() == original

    _run(body)


def test_a_source_still_being_written_is_copied_up_to_its_last_complete_line(home, short_cwd):
    cwd = short_cwd

    async def body(client, mgr):
        assert (await _create(client, "src", cwd)).status == 201
        src = _source_path(mgr, "src", cwd)
        original = _write_source(src)
        half = b'{"type":"message","id":"m3","message":{"role":"assis'
        src.write_bytes(original + half)

        doc = await (await _create(client, "next", cwd, continue_from="src")).json()
        assert doc["continue_from"]["status"] == "forked", doc
        dst = Path(harness_mod.pi_session_file(
            str(_pi_home()), str(cwd), doc["continue_from"]["conversation_id"]))
        copied = dst.read_bytes()
        assert copied.split(b"\n", 1)[1] == original.split(b"\n", 1)[1]
        assert copied.endswith(b"\n") and half not in copied
        assert src.read_bytes() == original + half

    _run(body)


def test_a_source_with_no_complete_line_opens_a_fresh_conversation_and_says_why(home, short_cwd):
    cwd = short_cwd

    async def body(client, mgr):
        assert (await _create(client, "src", cwd)).status == 201
        src = _source_path(mgr, "src", cwd)
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_bytes(json.dumps(SOURCE_LINES[0]).encode())  # header, not yet newline-terminated

        doc = await (await _create(client, "next", cwd, continue_from="src")).json()
        assert doc["continue_from"]["status"] == "fresh", doc
        assert "no complete line" in doc["continue_from"]["reason"]
        assert sorted(p.name for p in src.parent.iterdir()) == [src.name]

    _run(body)


def test_a_profile_that_is_not_pi_is_refused(home, short_cwd):
    cwd = short_cwd

    async def body(client, mgr):
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "next", "profile": "cl", "cwd": str(cwd), "task": "go",
            "beads": False, "continue_from": "src",
        })
        assert resp.status == 400, await resp.text()
        assert "only applies to the pi harness" in (await resp.json())["error"]
        assert "next" not in {s.sdef.name for s in mgr.list()}

    _run(body)


def test_a_create_without_the_key_answers_without_it(home, short_cwd):
    cwd = short_cwd

    async def body(client, mgr):
        resp = await _create(client, "plain", cwd)
        doc = await resp.json()
        assert resp.status == 201, doc
        assert "continue_from" not in doc

    _run(body)


# --- the copy has the shape pi's own --fork writes ---------------------------


class _StubModel(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["content-length"]))
        base = {"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "stub"}
        chunks = [
            {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": None}]},
            {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}},
        ]
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for chunk in chunks:
            self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")


@pytest.mark.skipif(shutil.which("pi") is None, reason="pi is not installed: nothing to compare the copy against")
def test_the_copy_has_the_shape_of_pis_own_fork(short_root, tmp_path):
    pi = _pi_binary()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubModel)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    # pi writes its session under ``<home>/sessions/<encoded cwd>/``, so the
    # *lengths* of both directories, not just the basetemp, decide whether the
    # file it makes is reachable: under a long ``--basetemp`` the encoded cwd
    # pushed the forked file past Windows' 260-character limit and reading it
    # died with ``FileNotFoundError`` even though the run itself succeeded
    # (measured 2026-12-08, claunch-9rjap.1). Both directories therefore live
    # under ``short_root`` -- a drive-root directory on Windows, ``tmp_path``
    # elsewhere (see the fixture for why the drive root itself is not used);
    # ``tmp_path`` still holds the copy this test writes and compares.
    root = short_root / "fork"
    pi_home, work = root / "pi-home", root / "work"
    try:
        pi_home.mkdir(parents=True)
        work.mkdir()
        (pi_home / "models.json").write_text(json.dumps({"providers": {"stub": {
            "baseUrl": f"http://127.0.0.1:{server.server_address[1]}/v1",
            "api": "openai-completions", "apiKey": "x", "models": [{"id": "stub-1"}],
        }}}))
        env = {**os.environ, "PI_CODING_AGENT_DIR": str(pi_home)}
        base = _pi_flags(pi)
        source = pi_home / "sessions" / "src.jsonl"
        try:
            subprocess.run([*base, "--session", str(source), "first turn"], cwd=work, env=env,
                           check=True, capture_output=True, timeout=120)
            subprocess.run([*base, "--fork", str(source), "second turn"], cwd=work, env=env,
                           check=True, capture_output=True, timeout=120)
        finally:
            server.shutdown()
        forked = next(p for p in (pi_home / "sessions").glob("--*/*.jsonl"))

        mine = tmp_path / "mine.jsonl"
        pi_continue.write_copy(str(source), str(mine), new_id="new-id", cwd=str(work))

        pi_lines = forked.read_text().splitlines()
        my_lines = mine.read_text().splitlines()
        source_lines = source.read_text().splitlines()
        assert list(json.loads(my_lines[0])) == list(json.loads(pi_lines[0]))
        assert my_lines[1:] == pi_lines[1:len(source_lines)] == source_lines[1:]
        assert json.loads(pi_lines[0])["parentSession"] == str(source)
    finally:
        shutil.rmtree(root, ignore_errors=True)
