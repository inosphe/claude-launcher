"""Test worker logs (claunch-i5bqz.26): the daemon's store, the masking, the
worker's streams, the routes and an old daemon."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time

import pytest

from claude_launcher import log_redact, worker_lease, worker_logs
from claude_launcher.daemon import pool_logs
from claude_launcher.daemon.pool_logs import LogError, LogStore

from _pool_daemon import make_repo
from test_worker_pool import JOB, PLATFORM, SECRET, Clock, _approved, _claim, _pool


def _store(tmp_path, clock=None, **limits):
    values = {**pool_logs.DEFAULTS, **limits}
    return LogStore(tmp_path / "logs", limits=lambda: values, clock=clock or Clock())


# ---- masking ---------------------------------------------------------------- #

@pytest.mark.parametrize("text, kept, gone", [
    ("git fetch https://bot:ghp_abcdef123456@github.com/o/r", "https://***@github.com/o/r",
     "ghp_abcdef123456"),
    ("Authorization: Bearer abcdefgh12345678", "Authorization: Bearer ***", "abcdefgh12345678"),
    ("curl -H 'authorization: token zzzzzzzzzz'", "authorization: token ***", "zzzzzzzzzz"),
    ("GITHUB_TOKEN=ghs_0123456789 uv sync", "GITHUB_TOKEN=*** uv sync", "ghs_0123456789"),
    ('{"api_key": "k-123456789"}', '"api_key": ***', "k-123456789"),
    ("password: hunter2hunter2", "password: ***", "hunter2hunter2"),
])
def test_credential_shapes_are_masked(text, kept, gone):
    out = log_redact.redact(text)
    assert kept in out and gone not in out


def test_a_pytest_node_id_with_auth_in_its_name_is_left_alone():
    line = "tests/test_auth.py::test_token_refresh PASSED"
    assert log_redact.redact(line) == line


def test_author_and_authority_are_not_secret_names():
    line = "author: Jane Doe, authority=ca.example, auth_token=abcdef1234"
    assert log_redact.redact(line) == "author: Jane Doe, authority=ca.example, auth_token=***"
    assert log_redact.secret_env_values({"GIT_AUTHOR_NAME": "Jane Doe"}) == []


def test_secret_values_from_the_environment_are_masked_by_value():
    env = {"MY_SERVICE_TOKEN": "plain-value-xyz", "PATH": "/usr/bin", "SHORT_SECRET": "abc"}
    values = log_redact.secret_env_values(env)
    assert values == ["plain-value-xyz"]
    out = log_redact.Redactor(values)("echo plain-value-xyz and /usr/bin")
    assert out == "echo *** and /usr/bin"


# ---- the daemon's store ----------------------------------------------------- #

def test_pieces_append_in_order_and_a_wrong_offset_is_refused_with_the_position(tmp_path):
    st = _store(tmp_path)
    assert st.append_lease("l-1", "testing", {"offset": 0, "text": "one\n"}) == 4
    assert st.append_lease("l-1", "testing", {"offset": 4, "text": "two\n"}) == 8
    with pytest.raises(LogError) as err:
        st.append_lease("l-1", "testing", {"offset": 4, "text": "two\n"})
    assert err.value.status == 409 and err.value.code == "offset_mismatch"
    assert err.value.stored == 8
    assert st.read_lease("l-1", "testing", 0)["text"] == "one\ntwo\n"


def test_a_declared_gap_leaves_a_marker(tmp_path):
    st = _store(tmp_path)
    st.append_lease("l-1", "setup", {"offset": 0, "text": "a\n"})
    assert st.append_lease("l-1", "setup", {"from": 2, "offset": 50, "text": "b\n"}) == 52
    assert st.read_lease("l-1", "setup", 0)["text"] == "a\n[48 bytes the worker could not send]\nb\n"
    # The worker's numbering continues past the gap.
    assert st.append_lease("l-1", "setup", {"offset": 52, "text": "c\n"}) == 54


def test_masking_on_the_daemon_keeps_the_workers_numbering(tmp_path):
    st = _store(tmp_path)
    text = "url https://u:averylongpassword@h/x\n"
    end = st.append_lease("l-1", "testing", {"offset": 0, "text": text})
    assert end == len(text.encode())
    assert st.append_lease("l-1", "testing", {"offset": end, "text": "next\n"}) == end + 5
    got = st.read_lease("l-1", "testing", 0)["text"]
    assert "averylongpassword" not in got and got.endswith("next\n")


def test_a_restarted_worker_process_starts_its_log_at_zero(tmp_path):
    st = _store(tmp_path)
    assert st.append_worker("w-1", {"offset": 0, "text": "first run\n", "session": "a"}) == 10
    assert st.append_worker("w-1", {"offset": 0, "text": "second run\n", "session": "b"}) == 11
    assert st.append_worker("w-1", {"offset": 11, "text": "more\n", "session": "b"}) == 16
    text = st.read_worker("w-1", 0)["text"]
    assert text.startswith("first run\n[worker process restarted at ")
    assert text.endswith("]\nsecond run\nmore\n")


def test_over_the_limit_the_newest_part_is_kept_and_the_drop_is_counted(tmp_path):
    st = _store(tmp_path, log_phase_bytes=1000)
    offset = 0
    for i in range(60):
        offset = st.append_lease("l-1", "setup", {"offset": offset, "text": f"line {i:04d} xxxxxxxx\n"})
    phases = st.lease_phases("l-1")
    assert phases[0]["phase"] == "setup" and phases[0]["dropped"] > 0
    data = (tmp_path / "logs" / "leases" / "l-1" / "setup.log").read_bytes()
    assert len(data) <= 1000 and data.endswith(b"line 0059 xxxxxxxx\n")
    # A read from before what is kept starts at the first byte kept.
    chunk = st.read_lease("l-1", "setup", 0)
    assert chunk["start"] == phases[0]["dropped"] and chunk["text"].startswith("line ")
    # The worker's next piece is still taken where it was.
    assert st.append_lease("l-1", "setup", {"offset": offset, "text": "end\n"}) == offset + 4


def test_sweep_removes_old_and_oversize_logs_but_never_a_running_lease(tmp_path):
    clock = Clock()
    st = _store(tmp_path, clock, log_keep_days=1.0, log_total_bytes=2 * 1024 * 1024)
    for lid in ("l-old", "l-run", "l-new"):
        st.append_lease(lid, "testing", {"offset": 0, "text": "x\n"})
    st.append_worker("w-1", {"offset": 0, "text": "y\n", "session": "s"})
    old = time.time() - 3 * 86400
    import os

    for lid in ("l-old", "l-run"):
        for f in (tmp_path / "logs" / "leases" / lid).iterdir():
            os.utime(f, (old, old))
    clock.now = time.time()
    removed = st.sweep(keep=["l-run"])
    assert any("l-old" in r for r in removed)
    assert not any("l-run" in r for r in removed)
    assert st.lease_phases("l-run") and st.lease_phases("l-new")
    assert not st.lease_phases("l-old")


@pytest.mark.parametrize("bad", ["../x", "a/b", "", "x" * 200, "l 1"])
def test_ids_are_checked_before_any_path_is_built(tmp_path, bad):
    st = _store(tmp_path)
    with pytest.raises(LogError) as err:
        st.append_lease(bad, "testing", {"offset": 0, "text": "x"})
    assert err.value.status in (400, 404)
    assert not (tmp_path / "x").exists()


def test_an_unknown_phase_is_refused(tmp_path):
    with pytest.raises(LogError):
        pool_logs.check_phase("../../etc")


# ---- the registry -------------------------------------------------------- #

def test_only_the_leases_own_worker_may_write_and_any_state_is_taken(tmp_path):
    pool = _pool(tmp_path)
    wid, _token, rec = _approved(pool)
    _wid2, _t2, rec2 = _approved(pool, name="w2", secret="t" * 40)
    pool.offer(dict(JOB))
    lid = _claim(pool, rec)["lease_id"]
    piece = {"protocol": 1, "streams": [{"phase": "testing", "offset": 0, "text": "dots\n"}]}
    with pytest.raises(worker_pool_error()) as err:
        pool.upload_log(rec2, lid, piece)
    assert err.value.status == 409 and err.value.code == "lease_not_yours"
    out = pool.upload_log(rec, lid, piece)
    assert out == {"stored": {"testing": 5}, "refused": [], "active": True}
    # Read while the lease runs.
    doc = pool.lease_log(lid)
    assert doc["state"] == "active" and doc["tails"][0]["text"] == "dots\n"
    assert pool._lease_view(pool.leases[lid])["log_bytes"] == 5
    # A repeated piece answers where the daemon is.
    again = pool.upload_log(rec, lid, piece)
    assert again["refused"] == ["testing"] and again["stored"] == {"testing": 5}
    with pytest.raises(worker_pool_error()) as err:
        pool.upload_log(rec, "l-nope", piece)
    assert err.value.status == 404


def worker_pool_error():
    from claude_launcher.daemon.worker_pool import PoolError

    return PoolError


# ---- the worker's streams ------------------------------------------------ #

def test_a_tape_that_dropped_bytes_declares_the_gap():
    tape = worker_logs.Tape(buffer_max=100)
    tape.sent[""] = 0
    tape.write("a" * 150)
    piece = tape.piece("")
    assert piece["from"] == 0 and piece["offset"] == tape.base > 0
    tape.ack("", piece["offset"] + len(piece["text"]))
    assert tape.piece("") is None and tape.pending("") == 0


def test_a_piece_never_splits_a_character():
    tape = worker_logs.Tape()
    tape.sent[""] = 0
    tape.write("가" * 10)  # 3 bytes each
    piece = tape.piece("", limit=10)
    assert piece["text"] == "가" * 3 and "�" not in piece["text"]


def test_a_lease_tape_keeps_its_offsets_after_dropping_what_was_acked():
    # Review of claunch-i5bqz.26: a lease uploading every 0.05 s lost every
    # byte written after its first ack.
    log = worker_logs.LeaseLog(lambda text: text)
    log.line("setup", "$ cmd")
    assert log.pieces() == [{"phase": "setup", "offset": 0, "text": "$ cmd\n"}]
    log.ack({"setup": 6})
    log.output("setup", "hello\n")
    log.line("setup", "[exit 0]")
    assert log.pieces() == [{"phase": "setup", "offset": 6, "text": "hello\n[exit 0]\n"}]
    assert log.tapes["setup"].base == 6


def test_a_partial_line_waits_so_a_secret_is_masked_whole():
    lease_log = worker_logs.LeaseLog(log_redact.Redactor(["supersecretvalue"]))
    lease_log.output("testing", "token supersec")
    lease_log.output("testing", "retvalue here\n")
    text = "".join(p["text"] for p in lease_log.pieces())
    assert "supersecretvalue" not in text and "***" in text


def test_an_old_daemon_stops_the_lease_upload_without_failing():
    lease_log = worker_logs.LeaseLog(log_redact.redact)
    lease_log.line("testing", "hello")
    calls = []

    async def post(path, body):
        calls.append(path)
        return 404, {}

    assert asyncio.run(lease_log.upload(post, "l-1")) is False
    assert lease_log.off and asyncio.run(lease_log.upload(post, "l-1")) is False
    assert calls == ["/pool/lease/l-1/log"]


def test_the_worker_log_goes_to_each_daemon_from_its_own_position(tmp_path):
    st = _store(tmp_path)
    book = worker_logs.WorkerLog()
    book.secrets(["daemon-token-123456"])
    logger = logging.getLogger("claunch.worker.test-logs")
    logger.addHandler(book)
    logger.setLevel(logging.INFO)
    try:
        logger.info("enrolled with daemon-token-123456")
    finally:
        logger.removeHandler(book)

    def daemon(wid):
        async def call(path, body):
            assert path == "/pool/worker-log"
            try:
                return 200, {"stored": st.append_worker(wid, body), "refused": False}
            except LogError as exc:
                return 200, {"stored": exc.stored, "refused": True}
        return call

    asyncio.run(book.upload("a", daemon("w-a")))
    asyncio.run(book.upload("b", daemon("w-b")))
    for wid in ("w-a", "w-b"):
        text = st.read_worker(wid, 0)["text"]
        assert "enrolled with ***" in text and "daemon-token-123456" not in text

    async def old(path, body):
        return 404, {}

    book.tape.write("more\n")
    asyncio.run(book.upload("c", old))
    assert book.off_until["c"] > time.monotonic()


# ---- a lease run, its output on the daemon ------------------------------- #

def _logging_daemon(store, seen):
    async def post(path, body):
        if path.endswith("/log"):
            stored = {}
            for piece in body["streams"]:
                try:
                    stored[piece["phase"]] = store.append_lease("l-log", piece["phase"], piece)
                except LogError as exc:
                    stored[piece["phase"]] = exc.stored
            return 200, {"stored": stored, "refused": [], "active": True}
        if path.endswith("/result"):
            seen.append(store.read_lease("l-log", "testing", 0)["text"])
        return 200, {"accepted": True}
    return post


def test_a_lease_sends_each_phase_with_commands_and_masked_output(tmp_path, monkeypatch):
    monkeypatch.setenv("POOL_TEST_API_TOKEN", "envsecret-0123456789")
    repo, sha, tree = make_repo(tmp_path, {
        "tests/test_out.py": "import os\n\n\ndef test_out():\n"
                             "    print('value', os.environ.get('POOL_TEST_API_TOKEN'))\n"})
    store = _store(tmp_path)
    seen = []
    ws = {"path": str(repo), "python": sys.executable,
          "setup": [sys.executable, "-c", "print('setup says hello')"]}
    lease = {"lease_id": "l-log", "job": {"job_id": "j-1", "kind": "targeted", "workspace": "ws",
                                          "commit": sha, "tree": tree, "args": ["-s"],
                                          "files": ["tests/test_out.py"]}}
    run = worker_lease.LeaseRun(lease, post=_logging_daemon(store, seen), workspace=ws, width=1,
                                platform=PLATFORM, root=tmp_path / "runs",
                                secrets=["worker-token-abcdef"])
    assert asyncio.run(run.run()) == "accepted"
    phases = [p["phase"] for p in store.lease_phases("l-log")]
    assert phases == ["fetching", "checkout", "setup", "testing", "reporting"]
    # The command's own output keeps its line ends: "\r\n" on Windows.
    setup = store.read_lease("l-log", "setup", 0)["text"].replace("\r\n", "\n")
    # A slot checkout logs why setup runs ahead of the command (claunch-i5bqz.41).
    first, second = setup.split("\n", 2)[:2]
    assert first.startswith("[setup runs: ") and first.endswith("]") and second.startswith("$ ")
    assert "setup says hello\n" in setup and "[exit 0 after " in setup
    testing = store.read_lease("l-log", "testing", 0)["text"]
    assert "-m pytest" in testing and "1 passed" in testing
    assert "envsecret-0123456789" not in testing and "value ***" in testing
    # The output was on the daemon before the result ended the lease.
    assert seen and "1 passed" in seen[0]
    assert "[outcome passed, exit 0" in store.read_lease("l-log", "reporting", 0)["text"]


def _waiting_lease(tmp_path, store, on_piece, setup=None):
    """A lease whose daemon calls ``on_piece(phase, text)`` for each piece
    it stores (review of claunch-i5bqz.26: output must reach the daemon
    while the command still runs, not only in the final drain)."""
    repo, sha, tree = make_repo(tmp_path, {"tests/test_ok.py": "def test_ok():\n    pass\n"})

    async def post(path, body):
        if path.endswith("/log"):
            stored = {}
            for piece in body["streams"]:
                try:
                    stored[piece["phase"]] = store.append_lease("l-live", piece["phase"], piece)
                except LogError as exc:
                    stored[piece["phase"]] = exc.stored
                on_piece(piece["phase"], piece["text"])
            return 200, {"stored": stored, "refused": [], "active": True}
        return 200, {"accepted": True}

    ws = {"path": str(repo), "python": sys.executable,
          "setup": setup or [sys.executable, "-c", "pass"]}
    lease = {"lease_id": "l-live", "job": {"job_id": "j-1", "kind": "targeted", "workspace": "ws",
                                           "commit": sha, "tree": tree,
                                           "files": ["tests/test_ok.py"]}}
    return worker_lease.LeaseRun(lease, post=post, workspace=ws, width=1, platform=PLATFORM,
                                 root=tmp_path / "runs", flush_every=0.05)


def test_a_running_commands_output_reaches_the_daemon_before_it_ends(tmp_path):
    # The setup command prints, then waits for a file only the daemon writes
    # once it has stored that line (the command line it echoes does not
    # hold the words, only the output does): it ends only if the upload went out
    # while it ran (it gives up, failing the setup, after 20 s).
    signal = tmp_path / "daemon-has-it"
    script = ("import pathlib, sys, time\n"
              "print('setup ' + 'started', flush=True)\n"
              f"p = pathlib.Path({str(signal)!r})\n"
              "end = time.monotonic() + 20\n"
              "while not p.exists():\n"
              "    if time.monotonic() > end:\n"
              "        sys.exit(3)\n"
              "    time.sleep(0.02)\n")
    store = _store(tmp_path)

    def on_piece(phase, text):
        if phase == "setup" and "setup started" in text:
            signal.touch()

    run = _waiting_lease(tmp_path, store, on_piece, setup=[sys.executable, "-c", script])
    assert asyncio.run(run.run()) == "accepted"
    assert run.outcome == "passed"
    # The command's own output keeps its line ends: "\r\n" on Windows.
    setup = store.read_lease("l-live", "setup", 0)["text"].replace("\r\n", "\n")
    assert "setup started\n" in setup and "[exit 0 after " in setup
    assert "1 passed" in store.read_lease("l-live", "testing", 0)["text"]


def test_the_fetch_command_reaches_the_daemon_while_the_fetch_runs(tmp_path, monkeypatch):
    import threading

    store = _store(tmp_path)
    seen = threading.Event()

    def hanging_fetch(repo, remote, sha, branch, say):
        say(f"$ git -C {repo} fetch --no-tags {remote} {sha}")
        if not seen.wait(20):  # the daemon never saw the line while it ran
            raise RuntimeError("the fetch line did not reach the daemon in time")

    def on_piece(phase, text):
        if phase == "fetching" and "$ git -C " in text:
            seen.set()

    monkeypatch.setattr(worker_lease.test_exec, "fetch_commit", hanging_fetch)
    run = _waiting_lease(tmp_path, store, on_piece)
    assert asyncio.run(run.run()) == "accepted"
    assert run.outcome == "passed"


def test_a_lease_on_a_daemon_without_log_routes_runs_as_before(tmp_path):
    repo, sha, tree = make_repo(tmp_path, {"tests/test_ok.py": "def test_ok():\n    pass\n"})
    paths = []

    async def post(path, body):
        paths.append(path)
        if path.endswith("/log"):
            return 404, {}  # aiohttp's 404 for a route it does not have
        return 200, {"accepted": True}

    ws = {"path": str(repo), "python": sys.executable, "setup": [sys.executable, "-c", "pass"]}
    lease = {"lease_id": "l-old", "job": {"job_id": "j-1", "kind": "targeted", "workspace": "ws",
                                          "commit": sha, "tree": tree, "files": ["tests/test_ok.py"]}}
    run = worker_lease.LeaseRun(lease, post=post, workspace=ws, width=1, platform=PLATFORM,
                                root=tmp_path / "runs", flush_every=0.05)
    assert asyncio.run(run.run()) == "accepted"
    assert run.outcome == "passed"
    assert paths.count("/pool/lease/l-old/log") == 1


# ---- the routes ---------------------------------------------------------- #

def test_http_log_routes(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        app = build_app(manager, "secret", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        person = {"Authorization": "Bearer secret"}
        try:
            async def enrol(name, secret):
                reg = await client.post("/pool/register", json={
                    "protocol": 1, "name": name, "platform": PLATFORM, "version": "0.1",
                    "workspaces": ["claunch"], "enroll_secret": secret})
                wid = (await reg.json())["worker_id"]
                await client.post(f"/api/pool/workers/{wid}/approve", headers=person)
                st = await client.post("/pool/register/status", json={
                    "protocol": 1, "worker_id": wid, "enroll_secret": secret})
                return wid, {"Authorization": f"Bearer {(await st.json())['token']}"}

            wid, auth = await enrol("w1", SECRET)
            _wid2, auth2 = await enrol("w2", "t" * 40)
            app["worker_pool"].offer(dict(JOB))
            lease = (await (await client.post("/pool/lease", headers=auth,
                                              json={"protocol": 1, "wait": 1})).json())["lease"]
            lid = lease["lease_id"]
            body = {"protocol": 1, "streams": [{"phase": "testing", "offset": 0,
                                                "text": "collected 3 items\n"}]}
            # No worker token, another worker's token: refused.
            assert (await client.post(f"/pool/lease/{lid}/log", json=body)).status == 401
            resp = await client.post(f"/pool/lease/{lid}/log", json=body, headers=auth2)
            assert resp.status == 409 and (await resp.json())["code"] == "lease_not_yours"
            resp = await client.post(f"/pool/lease/{lid}/log", json=body, headers=auth)
            assert resp.status == 200 and (await resp.json())["stored"] == {"testing": 18}
            bad = {"protocol": 1, "streams": [{"phase": "../x", "offset": 0, "text": "x"}]}
            resp = await client.post(f"/pool/lease/{lid}/log", json=bad, headers=auth)
            assert resp.status == 400
            resp = await client.post("/pool/worker-log", headers=auth, json={
                "protocol": 1, "offset": 0, "text": "heartbeat failed\n", "session": "s1"})
            assert resp.status == 200 and (await resp.json())["stored"] == 17
            # Reads: the daemon's own auth, while the lease runs.
            assert (await client.get(f"/api/pool/leases/{lid}/log")).status == 401
            doc = await (await client.get(f"/api/pool/leases/{lid}/log", headers=person)).json()
            assert doc["state"] == "active" and doc["tails"][0]["text"] == "collected 3 items\n"
            doc = await (await client.get(f"/api/pool/leases/{lid}/log?phase=testing&offset=10",
                                          headers=person)).json()
            assert doc["chunk"]["text"] == "3 items\n" and doc["chunk"]["end"] == 18
            resp = await client.get(f"/api/pool/leases/{lid}/log?phase=nope", headers=person)
            assert resp.status == 400
            doc = await (await client.get(f"/api/pool/workers/{wid}/log", headers=person)).json()
            assert doc["chunk"]["text"] == "heartbeat failed\n"
            leases = await (await client.get("/api/pool/leases", headers=person)).json()
            assert leases["leases"][0]["log_bytes"] == 18
        finally:
            await client.close()
            await manager.shutdown_all()

    asyncio.run(run())


# ---- the CLI ------------------------------------------------------------- #

class _PoolClient:
    """``client.get`` answered by a WorkerPool, the way the routes answer it.
    After ``finish_after`` reads the lease writes one more line and ends."""

    def __init__(self, pool, rec, lid, finish_after):
        self.pool, self.rec, self.lid = pool, rec, lid
        self.reads = 0
        self.finish_after = finish_after

    def get(self, path, **_):
        from urllib.parse import parse_qs, urlsplit

        self.reads += 1
        if self.reads == self.finish_after:
            self.pool.upload_log(self.rec, self.lid, {"protocol": 1, "streams": [
                {"phase": "testing", "offset": 7, "text": "3 passed\n"}]})
            self.pool.leases[self.lid]["state"] = "done"
        url = urlsplit(path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        num = lambda k: int(q[k]) if k in q else None  # noqa: E731
        if url.path.endswith(f"/leases/{self.lid}/log"):
            return self.pool.lease_log(self.lid, q.get("phase"), num("offset"),
                                       num("limit") or pool_logs.READ_MAX)
        return self.pool.worker_log(url.path.split("/")[-2], num("offset"))


def test_cli_follows_a_running_lease_to_its_end(tmp_path, monkeypatch, capsys):
    import argparse

    from claude_launcher import cli_window

    pool = _pool(tmp_path)
    _wid, _token, rec = _approved(pool)
    pool.offer(dict(JOB))
    lid = _claim(pool, rec)["lease_id"]
    pool.upload_log(rec, lid, {"protocol": 1, "streams": [
        {"phase": "setup", "offset": 0, "text": "$ uv sync\n"},
        {"phase": "testing", "offset": 0, "text": "...\n..\n"}]})
    client = _PoolClient(pool, rec, lid, finish_after=3)
    monkeypatch.setattr(cli_window, "_client", lambda: client)
    monkeypatch.setattr(cli_window, "FOLLOW_EVERY", 0.0)
    args = argparse.Namespace(id=lid, phase=None, offset=None, follow=True, json=False)
    assert cli_window._cmd_pool_log(args) == 0
    out = capsys.readouterr().out
    assert out.startswith("== setup (10 bytes) ==\n$ uv sync\n== testing (7 bytes) ==\n...\n..\n")
    assert out.endswith("3 passed\n") and out.count("3 passed") == 1


def test_cli_worker_log(tmp_path, monkeypatch, capsys):
    import argparse

    from claude_launcher import cli_window

    pool = _pool(tmp_path)
    wid, _token, rec = _approved(pool)
    pool.upload_worker_log(rec, {"protocol": 1, "offset": 0, "text": "policy: takes work\n",
                                 "session": "s"})
    monkeypatch.setattr(cli_window, "_client", lambda: _PoolClient(pool, rec, "-", 0))
    args = argparse.Namespace(id=wid, offset=None, follow=False, json=False)
    assert cli_window._cmd_pool_worker_log(args) == 0
    assert capsys.readouterr().out == "policy: takes work\n"
