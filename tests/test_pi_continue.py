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


def test_a_source_conversation_is_copied_to_the_pinned_path_and_left_untouched(home, tmp_path):
    async def body(client, mgr):
        assert (await _create(client, "src", tmp_path)).status == 201
        src = _source_path(mgr, "src", tmp_path)
        original = _write_source(src)

        resp = await _create(client, "next", tmp_path, continue_from="src")
        doc = await resp.json()
        assert resp.status == 201, doc
        cont = doc["continue_from"]
        assert cont["from"] == "src" and cont["status"] == "forked" and "reason" not in cont

        new_id = mgr.get("next").sdef.conversation_id
        assert new_id == cont["conversation_id"]
        dst = Path(harness_mod.pi_session_file(str(_pi_home()), str(tmp_path), new_id))
        lines = dst.read_bytes().split(b"\n")
        header = json.loads(lines[0])
        assert header["id"] == new_id and header["parentSession"] == str(src)
        assert header["cwd"] == str(tmp_path)
        assert b"\n".join(lines[1:]) == original.split(b"\n", 1)[1]
        assert src.read_bytes() == original
        assert not list(dst.parent.glob("*.tmp"))

    _run(body)


def test_a_restart_opens_the_copy_not_the_source(home, tmp_path):
    async def body(client, mgr):
        assert (await _create(client, "src", tmp_path)).status == 201
        src = _source_path(mgr, "src", tmp_path)
        _write_source(src)
        assert (await _create(client, "next", tmp_path, continue_from="src")).status == 201

        sdef = mgr.get("next").sdef
        restored = harness_mod.normalize(type(sdef).from_dict(sdef.to_dict()), restoring=True)
        argv, env, _ = harness_mod.build_command(restored, restoring=True)
        opened = argv[argv.index("--session") + 1]
        assert opened == harness_mod.pi_session_file(
            env["PI_CODING_AGENT_DIR"], str(tmp_path), sdef.conversation_id)
        assert opened != str(src) and Path(opened).is_file()

    _run(body)


def test_an_unknown_source_session_opens_a_fresh_conversation_and_says_why(home, tmp_path):
    async def body(client, mgr):
        resp = await _create(client, "next", tmp_path, continue_from="nobody")
        doc = await resp.json()
        assert resp.status == 201, doc
        assert doc["continue_from"]["status"] == "fresh"
        assert "no session" in doc["continue_from"]["reason"]
        conv = mgr.get("next").sdef.conversation_id
        assert not Path(harness_mod.pi_session_file(str(_pi_home()), str(tmp_path), conv)).exists()

    _run(body)


def test_a_deleted_conversation_file_opens_a_fresh_conversation_and_says_why(home, tmp_path):
    async def body(client, mgr):
        assert (await _create(client, "src", tmp_path)).status == 201
        src = _source_path(mgr, "src", tmp_path)
        _write_source(src)
        src.unlink()

        doc = await (await _create(client, "next", tmp_path, continue_from="src")).json()
        assert doc["continue_from"]["status"] == "fresh"
        assert "missing" in doc["continue_from"]["reason"]
        assert "conversation_id" not in doc["continue_from"]

    _run(body)


def test_a_failed_write_opens_a_fresh_conversation_and_leaves_no_file(home, tmp_path, monkeypatch):
    async def body(client, mgr):
        assert (await _create(client, "src", tmp_path)).status == 201
        src = _source_path(mgr, "src", tmp_path)
        _write_source(src)

        def broken(*_a, **_k):
            raise OSError("disk full")

        monkeypatch.setattr(pi_continue.os, "replace", broken)
        doc = await (await _create(client, "next", tmp_path, continue_from="src")).json()
        assert doc["continue_from"]["status"] == "fresh"
        assert "disk full" in doc["continue_from"]["reason"]
        assert sorted(p.name for p in src.parent.iterdir()) == [src.name]

    _run(body)


def test_a_create_that_fails_after_the_copy_removes_the_copy(home, tmp_path):
    async def body(client, mgr):
        assert (await _create(client, "src", tmp_path)).status == 201
        src = _source_path(mgr, "src", tmp_path)
        original = _write_source(src)
        assert (await _create(client, "dup", tmp_path)).status == 201

        resp = await _create(client, "dup", tmp_path, continue_from="src")
        assert resp.status == 409, await resp.text()
        assert sorted(p.name for p in src.parent.iterdir()) == [src.name]
        assert src.read_bytes() == original

    _run(body)


def test_a_source_still_being_written_is_copied_up_to_its_last_complete_line(home, tmp_path):
    async def body(client, mgr):
        assert (await _create(client, "src", tmp_path)).status == 201
        src = _source_path(mgr, "src", tmp_path)
        original = _write_source(src)
        half = b'{"type":"message","id":"m3","message":{"role":"assis'
        src.write_bytes(original + half)

        doc = await (await _create(client, "next", tmp_path, continue_from="src")).json()
        assert doc["continue_from"]["status"] == "forked", doc
        dst = Path(harness_mod.pi_session_file(
            str(_pi_home()), str(tmp_path), doc["continue_from"]["conversation_id"]))
        copied = dst.read_bytes()
        assert copied.split(b"\n", 1)[1] == original.split(b"\n", 1)[1]
        assert copied.endswith(b"\n") and half not in copied
        assert src.read_bytes() == original + half

    _run(body)


def test_a_source_with_no_complete_line_opens_a_fresh_conversation_and_says_why(home, tmp_path):
    async def body(client, mgr):
        assert (await _create(client, "src", tmp_path)).status == 201
        src = _source_path(mgr, "src", tmp_path)
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_bytes(json.dumps(SOURCE_LINES[0]).encode())  # header, not yet newline-terminated

        doc = await (await _create(client, "next", tmp_path, continue_from="src")).json()
        assert doc["continue_from"]["status"] == "fresh", doc
        assert "no complete line" in doc["continue_from"]["reason"]
        assert sorted(p.name for p in src.parent.iterdir()) == [src.name]

    _run(body)


def test_a_profile_that_is_not_pi_is_refused(home, tmp_path):
    async def body(client, mgr):
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "next", "profile": "cl", "cwd": str(tmp_path), "task": "go",
            "beads": False, "continue_from": "src",
        })
        assert resp.status == 400, await resp.text()
        assert "only applies to the pi harness" in (await resp.json())["error"]
        assert "next" not in {s.sdef.name for s in mgr.list()}

    _run(body)


def test_a_create_without_the_key_answers_without_it(home, tmp_path):
    async def body(client, mgr):
        resp = await _create(client, "plain", tmp_path)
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
def test_the_copy_has_the_shape_of_pis_own_fork(tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubModel)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    pi_home, work = tmp_path / "pi-home", tmp_path / "work"
    pi_home.mkdir()
    work.mkdir()
    (pi_home / "models.json").write_text(json.dumps({"providers": {"stub": {
        "baseUrl": f"http://127.0.0.1:{server.server_address[1]}/v1",
        "api": "openai-completions", "apiKey": "x", "models": [{"id": "stub-1"}],
    }}}))
    env = {**os.environ, "PI_CODING_AGENT_DIR": str(pi_home)}
    base = ["pi", "-p", "--no-extensions", "--no-skills", "--no-context-files", "--no-mcp",
            "--provider", "stub", "--model", "stub-1", "--thinking", "off"]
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
